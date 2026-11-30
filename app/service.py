"""业务逻辑：登记、试算、开单、退捐、额度释放、捐赠证明。

核心不变量：
1. 赞助方可用额度 = 登记额度 - 未释放的出单单据占用的额度。
2. 试算只纳入「未开单且未退捐」的捐款，快照全场结果并带 state_version。
3. 开单只认与当前 state_version 一致的试算，且只针对该试算中列出的一笔捐款；
   单据上的各家金额从试算快照复制、锁定，开单不重算全场。
4. 待配捐款或可用额度变动都会 bump state_version，旧试算随即失效。
5. 同笔捐款重复开单返回原单（幂等），不消耗额度、不重复锁定。
6. 退捐只影响后续试算/开单，已开单据保留可查。
7. 只有登记「某家已全数收回该单款项」才释放该家在该单上的额度；
   同一家在同一单上重复登记不重复释放。
8. 捐赠证明只计捐款本金；一笔款项至多出现在一份有效证明上，
   已退款项绝不出现在有效证明中（active_certificate_lines 主键强约束）。
9. 证明内任一款项退捐时，退捐、原证明作废、按原抬头换发新证明在同一事务生效；
   任一步失败整体回滚，退捐与证明状态照旧。
"""

from __future__ import annotations

import json
import sqlite3
import uuid
from datetime import datetime, timezone
from typing import Dict, List, Optional, Tuple

from .allocator import AllocationResult, DonationInput, SponsorInput, allocate
from .db import Database, bump_state_version, get_state_version


class ApiError(Exception):
    def __init__(self, status_code: int, detail: str):
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


class MatchingService:
    def __init__(self, db: Database):
        self.db = db

    # ---------- 查询辅助 ----------

    def _sponsor_rows(self, conn: sqlite3.Connection) -> List[sqlite3.Row]:
        return conn.execute("SELECT * FROM sponsors ORDER BY id").fetchall()

    def _sponsor_projects(self, conn: sqlite3.Connection) -> Dict[int, set]:
        projects: Dict[int, set] = {}
        for row in conn.execute("SELECT sponsor_id, project FROM sponsor_projects"):
            projects.setdefault(row["sponsor_id"], set()).add(row["project"])
        return projects

    def _committed_by_sponsor(self, conn: sqlite3.Connection) -> Dict[int, int]:
        rows = conn.execute(
            "SELECT sponsor_id, COALESCE(SUM(amount_cents), 0) AS total "
            "FROM voucher_lines WHERE released_at IS NULL GROUP BY sponsor_id"
        ).fetchall()
        return {r["sponsor_id"]: r["total"] for r in rows}

    def _released_by_sponsor(self, conn: sqlite3.Connection) -> Dict[int, int]:
        rows = conn.execute(
            "SELECT sponsor_id, COALESCE(SUM(amount_cents), 0) AS total "
            "FROM voucher_lines WHERE released_at IS NOT NULL GROUP BY sponsor_id"
        ).fetchall()
        return {r["sponsor_id"]: r["total"] for r in rows}

    def _sponsor_available(
        self, conn: sqlite3.Connection, sponsor_id: int
    ) -> int:
        row = conn.execute(
            "SELECT quota_cents FROM sponsors WHERE id = ?", (sponsor_id,)
        ).fetchone()
        if row is None:
            raise ApiError(404, "赞助方不存在")
        committed = self._committed_by_sponsor(conn).get(sponsor_id, 0)
        return row["quota_cents"] - committed

    def _sponsor_out(self, conn: sqlite3.Connection, sponsor: sqlite3.Row):
        committed = self._committed_by_sponsor(conn).get(sponsor["id"], 0)
        released = self._released_by_sponsor(conn).get(sponsor["id"], 0)
        projects = self._sponsor_projects(conn).get(sponsor["id"], set())
        return {
            "id": sponsor["id"],
            "name": sponsor["name"],
            "quota_cents": sponsor["quota_cents"],
            "available_cents": sponsor["quota_cents"] - committed,
            "committed_cents": committed,
            "released_cents": released,
            "projects": sorted(projects),
            "created_at": sponsor["created_at"],
        }

    # ---------- 登记 ----------

    def create_sponsor(
        self, name: str, quota_cents: int, projects: List[str]
    ) -> dict:
        now = _now()
        with self.db.tx() as conn:
            cur = conn.execute(
                "INSERT INTO sponsors(name, quota_cents, created_at) VALUES (?, ?, ?)",
                (name, quota_cents, now),
            )
            sponsor_id = int(cur.lastrowid)
            for project in projects:
                conn.execute(
                    "INSERT INTO sponsor_projects(sponsor_id, project) VALUES (?, ?)",
                    (sponsor_id, project),
                )
            # 新赞助额度入库后，旧试算的可用额度前提已变，作废。
            bump_state_version(conn)
            sponsor = conn.execute(
                "SELECT * FROM sponsors WHERE id = ?", (sponsor_id,)
            ).fetchone()
            return self._sponsor_out(conn, sponsor)

    def list_sponsors(self) -> List[dict]:
        with self.db.tx() as conn:
            return [self._sponsor_out(conn, r) for r in self._sponsor_rows(conn)]

    def get_sponsor(self, sponsor_id: int) -> dict:
        with self.db.tx() as conn:
            sponsor = conn.execute(
                "SELECT * FROM sponsors WHERE id = ?", (sponsor_id,)
            ).fetchone()
            if sponsor is None:
                raise ApiError(404, "赞助方不存在")
            return self._sponsor_out(conn, sponsor)

    def create_donation(self, donor_name: str, project: str, amount_cents: int) -> dict:
        now = _now()
        with self.db.tx() as conn:
            cur = conn.execute(
                "INSERT INTO donations(donor_name, project, amount_cents, created_at) "
                "VALUES (?, ?, ?, ?)",
                (donor_name, project, amount_cents, now),
            )
            donation_id = int(cur.lastrowid)
            bump_state_version(conn)
            return self._donation_out(conn, donation_id)

    def _donation_out(self, conn: sqlite3.Connection, donation_id: int) -> dict:
        row = conn.execute(
            "SELECT * FROM donations WHERE id = ?", (donation_id,)
        ).fetchone()
        if row is None:
            raise ApiError(404, "捐款不存在")
        voucher = conn.execute(
            "SELECT id FROM vouchers WHERE donation_id = ?", (donation_id,)
        ).fetchone()
        active_cert = conn.execute(
            "SELECT certificate_id FROM active_certificate_lines "
            "WHERE donation_id = ?",
            (donation_id,),
        ).fetchone()
        if row["refunded_at"] is not None:
            status = "已退捐"
        elif voucher is not None:
            status = "已开单"
        else:
            status = "待配捐"
        return {
            "id": row["id"],
            "donor_name": row["donor_name"],
            "project": row["project"],
            "amount_cents": row["amount_cents"],
            "created_at": row["created_at"],
            "status": status,
            "refunded_at": row["refunded_at"],
            "refund_reason": row["refund_reason"],
            "voucher_id": voucher["id"] if voucher else None,
            "certificate_id": (
                active_cert["certificate_id"] if active_cert else None
            ),
        }

    def list_donations(self) -> List[dict]:
        with self.db.tx() as conn:
            ids = [
                r["id"]
                for r in conn.execute(
                    "SELECT id FROM donations ORDER BY id"
                ).fetchall()
            ]
            return [self._donation_out(conn, i) for i in ids]

    def get_donation(self, donation_id: int) -> dict:
        with self.db.tx() as conn:
            return self._donation_out(conn, donation_id)

    # ---------- 试算 ----------

    def _pending_donation_rows(
        self, conn: sqlite3.Connection
    ) -> List[sqlite3.Row]:
        return conn.execute(
            "SELECT d.* FROM donations d "
            "LEFT JOIN vouchers v ON v.donation_id = d.id "
            "WHERE d.refunded_at IS NULL AND v.id IS NULL "
            "ORDER BY d.id"
        ).fetchall()

    def _run_trial(
        self, conn: sqlite3.Connection
    ) -> Tuple[AllocationResult, List[sqlite3.Row], List[sqlite3.Row]]:
        sponsors = self._sponsor_rows(conn)
        projects = self._sponsor_projects(conn)
        pending = self._pending_donation_rows(conn)
        committed = self._committed_by_sponsor(conn)

        sponsor_inputs = [
            SponsorInput(
                id=s["id"],
                name=s["name"],
                available_cents=s["quota_cents"] - committed.get(s["id"], 0),
                projects=frozenset(projects.get(s["id"], set())),
            )
            for s in sponsors
        ]
        donation_inputs = [
            DonationInput(
                id=d["id"],
                donor_name=d["donor_name"],
                project=d["project"],
                amount_cents=d["amount_cents"],
            )
            for d in pending
        ]
        result = allocate(sponsor_inputs, donation_inputs)
        return result, pending, sponsors

    def create_trial(self) -> dict:
        with self.db.tx() as conn:
            version = get_state_version(conn)
            result, pending, sponsors = self._run_trial(conn)
            sponsor_order = {s["id"]: s for s in sponsors}
            committed = self._committed_by_sponsor(conn)

            donations_payload = []
            for donation in pending:
                lines = []
                inner = result.allocations.get(donation["id"], {})
                for sponsor_id in sorted(
                    inner, key=lambda sid: sponsor_order[sid]["id"]
                ):
                    lines.append(
                        {
                            "sponsor_id": sponsor_id,
                            "sponsor_name": sponsor_order[sponsor_id]["name"],
                            "amount_cents": inner[sponsor_id],
                        }
                    )
                donations_payload.append(
                    {
                        "donation_id": donation["id"],
                        "donor_name": donation["donor_name"],
                        "project": donation["project"],
                        "amount_cents": donation["amount_cents"],
                        "matched_cents": sum(l["amount_cents"] for l in lines),
                        "lines": lines,
                    }
                )

            sponsors_payload = []
            for sponsor in sponsors:
                used = result.sponsor_totals.get(sponsor["id"], 0)
                available = sponsor["quota_cents"] - committed.get(sponsor["id"], 0)
                sponsors_payload.append(
                    {
                        "sponsor_id": sponsor["id"],
                        "sponsor_name": sponsor["name"],
                        "available_cents": available,
                        "used_cents": used,
                        "remaining_cents": available - used,
                    }
                )

            trial_id = uuid.uuid4().hex
            payload = {
                "total_cents": result.total_cents,
                "donations": donations_payload,
                "sponsors": sponsors_payload,
            }
            now = _now()
            conn.execute(
                "INSERT INTO trials(id, state_version, created_at, total_cents, payload) "
                "VALUES (?, ?, ?, ?, ?)",
                (trial_id, version, now, result.total_cents, json.dumps(payload)),
            )
            return {
                "id": trial_id,
                "state_version": version,
                "created_at": now,
                "total_cents": result.total_cents,
                "donations": donations_payload,
                "sponsors": sponsors_payload,
            }

    def get_trial(self, trial_id: str) -> dict:
        with self.db.tx() as conn:
            trial = conn.execute(
                "SELECT * FROM trials WHERE id = ?", (trial_id,)
            ).fetchone()
            if trial is None:
                raise ApiError(404, "试算不存在")
            payload = json.loads(trial["payload"])
            return {
                "id": trial["id"],
                "state_version": trial["state_version"],
                "created_at": trial["created_at"],
                "total_cents": trial["total_cents"],
                "donations": payload["donations"],
                "sponsors": payload["sponsors"],
            }

    # ---------- 开单 ----------

    def _voucher_out(self, conn: sqlite3.Connection, voucher_id: int) -> dict:
        row = conn.execute(
            "SELECT * FROM vouchers WHERE id = ?", (voucher_id,)
        ).fetchone()
        if row is None:
            raise ApiError(404, "汇款单不存在")
        donation = conn.execute(
            "SELECT refunded_at FROM donations WHERE id = ?", (row["donation_id"],)
        ).fetchone()
        line_rows = conn.execute(
            "SELECT * FROM voucher_lines WHERE voucher_id = ? ORDER BY id",
            (voucher_id,),
        ).fetchall()
        lines = [
            {
                "sponsor_id": lr["sponsor_id"],
                "sponsor_name": lr["sponsor_name"],
                "amount_cents": lr["amount_cents"],
                "released": lr["released_at"] is not None,
                "released_at": lr["released_at"],
            }
            for lr in line_rows
        ]
        return {
            "id": row["id"],
            "donation_id": row["donation_id"],
            "trial_id": row["trial_id"],
            "total_cents": row["total_cents"],
            "donor_name": row["donor_name"],
            "project": row["project"],
            "donation_amount_cents": row["donation_amount_cents"],
            "created_at": row["created_at"],
            "donation_refunded": donation["refunded_at"] is not None,
            "donation_refunded_at": donation["refunded_at"],
            "fully_released": all(l["released"] for l in lines) if lines else True,
            "lines": lines,
        }

    def issue_voucher(self, trial_id: str, donation_id: int) -> Tuple[dict, bool]:
        """返回 (单据, 是否新建)。同一笔捐款已有单据时返回原单。"""

        with self.db.tx() as conn:
            existing = conn.execute(
                "SELECT id FROM vouchers WHERE donation_id = ?", (donation_id,)
            ).fetchone()
            if existing is not None:
                # 同笔重报：取原单，不重算、不重复锁定。
                return self._voucher_out(conn, existing["id"]), False

            trial = conn.execute(
                "SELECT * FROM trials WHERE id = ?", (trial_id,)
            ).fetchone()
            if trial is None:
                raise ApiError(404, "试算不存在")
            version = get_state_version(conn)
            if trial["state_version"] != version:
                raise ApiError(
                    409,
                    "试算已过期：待配捐款或可用额度已变动，请重新试算",
                )

            donation = conn.execute(
                "SELECT * FROM donations WHERE id = ?", (donation_id,)
            ).fetchone()
            if donation is None:
                raise ApiError(404, "捐款不存在")
            if donation["refunded_at"] is not None:
                raise ApiError(409, "该捐款已退捐，不能开单")

            payload = json.loads(trial["payload"])
            entry = next(
                (
                    d
                    for d in payload["donations"]
                    if d["donation_id"] == donation_id
                ),
                None,
            )
            if entry is None:
                raise ApiError(409, "该捐款不在本次试算范围内，请重新试算")
            if not entry["lines"]:
                raise ApiError(409, "该捐款在本次试算中没有可配捐额度")

            # 锁定快照金额，逐个核对赞助方额度未被动用。
            committed = self._committed_by_sponsor(conn)
            for line in entry["lines"]:
                sponsor = conn.execute(
                    "SELECT quota_cents FROM sponsors WHERE id = ?",
                    (line["sponsor_id"],),
                ).fetchone()
                if sponsor is None:
                    raise ApiError(409, "试算中的赞助方已不存在")
                available = sponsor["quota_cents"] - committed.get(
                    line["sponsor_id"], 0
                )
                if line["amount_cents"] > available:
                    raise ApiError(
                        409,
                        f"赞助方 {line['sponsor_name']} 可用额度不足，请重新试算",
                    )

            total = sum(l["amount_cents"] for l in entry["lines"])
            now = _now()
            cur = conn.execute(
                "INSERT INTO vouchers(donation_id, trial_id, state_version_at_issue, "
                "total_cents, donor_name, project, donation_amount_cents, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    donation_id,
                    trial_id,
                    version,
                    total,
                    donation["donor_name"],
                    donation["project"],
                    donation["amount_cents"],
                    now,
                ),
            )
            voucher_id = int(cur.lastrowid)
            for line in entry["lines"]:
                conn.execute(
                    "INSERT INTO voucher_lines(voucher_id, sponsor_id, sponsor_name, "
                    "amount_cents) VALUES (?, ?, ?, ?)",
                    (
                        voucher_id,
                        line["sponsor_id"],
                        line["sponsor_name"],
                        line["amount_cents"],
                    ),
                )
            # 开单改变了待配捐款集合与赞助方可用额度，旧试算全部作废。
            bump_state_version(conn)
            return self._voucher_out(conn, voucher_id), True

    def get_voucher(self, voucher_id: int) -> dict:
        with self.db.tx() as conn:
            return self._voucher_out(conn, voucher_id)

    def list_vouchers(self) -> List[dict]:
        with self.db.tx() as conn:
            ids = [
                r["id"]
                for r in conn.execute("SELECT id FROM vouchers ORDER BY id").fetchall()
            ]
            return [self._voucher_out(conn, i) for i in ids]

    # ---------- 退捐 ----------

    def refund_donation(self, donation_id: int, reason: Optional[str]) -> dict:
        with self.db.tx() as conn:
            donation = conn.execute(
                "SELECT * FROM donations WHERE id = ?", (donation_id,)
            ).fetchone()
            if donation is None:
                raise ApiError(404, "捐款不存在")
            if donation["refunded_at"] is not None:
                raise ApiError(409, "该捐款已退捐，请勿重复登记")
            now = _now()
            conn.execute(
                "UPDATE donations SET refunded_at = ?, refund_reason = ? "
                "WHERE id = ?",
                (now, reason, donation_id),
            )
            # 该笔若在有效证明上：同一事务内作废原证明并按原抬头换发。
            # 任何一步失败整体回滚，退捐与证明状态照旧。
            active = conn.execute(
                "SELECT certificate_id FROM active_certificate_lines "
                "WHERE donation_id = ?",
                (donation_id,),
            ).fetchone()
            if active is not None:
                self._void_and_reissue_certificate(
                    conn, active["certificate_id"], now
                )
            # 退捐改变了待配捐款集合，旧试算作废。
            bump_state_version(conn)
            return self._donation_out(conn, donation_id)

    # ---------- 赞助方额度释放 ----------

    def release_sponsor_line(
        self, voucher_id: int, sponsor_id: int
    ) -> dict:
        with self.db.tx() as conn:
            voucher = conn.execute(
                "SELECT * FROM vouchers WHERE id = ?", (voucher_id,)
            ).fetchone()
            if voucher is None:
                raise ApiError(404, "汇款单不存在")
            line = conn.execute(
                "SELECT * FROM voucher_lines WHERE voucher_id = ? AND sponsor_id = ?",
                (voucher_id, sponsor_id),
            ).fetchone()
            if line is None:
                raise ApiError(404, "该汇款单上没有这家赞助方的出资")

            if line["released_at"] is not None:
                # 重复登记：原样返回，不重复释放。
                return {
                    "voucher_id": voucher_id,
                    "sponsor_id": sponsor_id,
                    "released": True,
                    "already_released": True,
                    "released_at": line["released_at"],
                    "sponsor_available_cents": self._sponsor_available(
                        conn, sponsor_id
                    ),
                }

            now = _now()
            conn.execute(
                "UPDATE voucher_lines SET released_at = ? WHERE id = ?",
                (now, line["id"]),
            )
            # 释放额度改变可用额度，旧试算作废。
            bump_state_version(conn)
            return {
                "voucher_id": voucher_id,
                "sponsor_id": sponsor_id,
                "released": True,
                "already_released": False,
                "released_at": now,
                "sponsor_available_cents": self._sponsor_available(conn, sponsor_id),
            }

    # ---------- 捐赠证明 ----------

    def _current_certificate_id(
        self, conn: sqlite3.Connection, certificate_id: int
    ) -> Optional[int]:
        """沿换发链走到头：链头是有效证明则返回其编号，否则 None。"""

        seen = set()
        current = certificate_id
        while current not in seen:
            seen.add(current)
            row = conn.execute(
                "SELECT status, replaced_by_id FROM certificates WHERE id = ?",
                (current,),
            ).fetchone()
            if row is None:
                return None
            if row["status"] == "valid":
                return current
            if row["replaced_by_id"] is None:
                return None
            current = row["replaced_by_id"]
        return None  # 链异常成环时视为无有效证明

    def _certificate_out(self, conn: sqlite3.Connection, certificate_id: int) -> dict:
        row = conn.execute(
            "SELECT * FROM certificates WHERE id = ?", (certificate_id,)
        ).fetchone()
        if row is None:
            raise ApiError(404, "捐赠证明不存在")
        line_rows = conn.execute(
            "SELECT cl.*, d.refunded_at FROM certificate_lines cl "
            "JOIN donations d ON d.id = cl.donation_id "
            "WHERE cl.certificate_id = ? ORDER BY cl.id",
            (certificate_id,),
        ).fetchall()
        lines = [
            {
                "donation_id": lr["donation_id"],
                "donor_name": lr["donor_name"],
                "project": lr["project"],
                "amount_cents": lr["amount_cents"],
                "refunded": lr["refunded_at"] is not None,
                "refunded_at": lr["refunded_at"],
            }
            for lr in line_rows
        ]
        return {
            "id": row["id"],
            "title": row["title"],
            "status": row["status"],
            "total_cents": row["total_cents"],
            "created_at": row["created_at"],
            "voided_at": row["voided_at"],
            "replaces_id": row["replaces_id"],
            "replaced_by_id": row["replaced_by_id"],
            "current_certificate_id": self._current_certificate_id(
                conn, certificate_id
            ),
            "lines": lines,
        }

    def issue_certificate(self, donation_ids: List[int], title: str) -> dict:
        """合开捐赠证明：只计捐款本金。

        所选款项有一笔已退或已列在有效证明上，整份申请拒绝（不落任何数据）。
        """
        ids = list(dict.fromkeys(donation_ids))
        with self.db.tx() as conn:
            rows = conn.execute(
                "SELECT * FROM donations WHERE id IN (%s)" % ",".join("?" * len(ids)),
                ids,
            ).fetchall()
            by_id = {r["id"]: r for r in rows}
            missing = [i for i in ids if i not in by_id]
            if missing:
                raise ApiError(404, f"捐款不存在: {missing}")
            refunded = [i for i in ids if by_id[i]["refunded_at"] is not None]
            if refunded:
                raise ApiError(
                    409, f"所选款项含已退捐 {refunded}，整份申请拒绝"
                )
            taken = conn.execute(
                "SELECT donation_id, certificate_id FROM active_certificate_lines "
                "WHERE donation_id IN (%s)" % ",".join("?" * len(ids)),
                ids,
            ).fetchall()
            if taken:
                conflict = [t["donation_id"] for t in taken]
                raise ApiError(
                    409,
                    f"所选款项 {conflict} 已列在有效证明上，整份申请拒绝",
                )

            total = sum(by_id[i]["amount_cents"] for i in ids)
            now = _now()
            cur = conn.execute(
                "INSERT INTO certificates(title, total_cents, status, created_at) "
                "VALUES (?, ?, 'valid', ?)",
                (title, total, now),
            )
            certificate_id = int(cur.lastrowid)
            try:
                for i in ids:
                    d = by_id[i]
                    conn.execute(
                        "INSERT INTO certificate_lines(certificate_id, donation_id, "
                        "donor_name, project, amount_cents) "
                        "VALUES (?, ?, ?, ?, ?)",
                        (
                            certificate_id,
                            i,
                            d["donor_name"],
                            d["project"],
                            d["amount_cents"],
                        ),
                    )
                    conn.execute(
                        "INSERT INTO active_certificate_lines"
                        "(donation_id, certificate_id) VALUES (?, ?)",
                        (i, certificate_id),
                    )
            except sqlite3.IntegrityError:
                # 并发下另一事务抢先占了某笔款项：整份拒绝。
                raise ApiError(
                    409, "所选款项已列在有效证明上，整份申请拒绝"
                )
            return self._certificate_out(conn, certificate_id)

    def get_certificate(self, certificate_id: int) -> dict:
        with self.db.tx() as conn:
            return self._certificate_out(conn, certificate_id)

    def list_certificates(self) -> List[dict]:
        with self.db.tx() as conn:
            ids = [
                r["id"]
                for r in conn.execute(
                    "SELECT id FROM certificates ORDER BY id"
                ).fetchall()
            ]
            return [self._certificate_out(conn, i) for i in ids]

    def _void_and_reissue_certificate(
        self, conn: sqlite3.Connection, certificate_id: int, now: str
    ) -> Optional[int]:
        """作废有效证明；仍有未退款项时按原抬头换发新编号证明。

        与触发它的退捐在同一事务内生效。返回新证明编号，无剩余款项时返回 None。
        """

        cert = conn.execute(
            "SELECT * FROM certificates WHERE id = ? AND status = 'valid'",
            (certificate_id,),
        ).fetchone()
        if cert is None:
            return None  # 已作废，无需重复处理
        conn.execute(
            "UPDATE certificates SET status = 'void', voided_at = ? WHERE id = ?",
            (now, certificate_id),
        )
        conn.execute(
            "DELETE FROM active_certificate_lines WHERE certificate_id = ?",
            (certificate_id,),
        )

        remaining = conn.execute(
            "SELECT cl.donation_id, cl.donor_name, cl.project, cl.amount_cents "
            "FROM certificate_lines cl "
            "JOIN donations d ON d.id = cl.donation_id "
            "WHERE cl.certificate_id = ? AND d.refunded_at IS NULL "
            "ORDER BY cl.id",
            (certificate_id,),
        ).fetchall()
        if not remaining:
            return None  # 款项退完，无有效证明

        total = sum(r["amount_cents"] for r in remaining)
        cur = conn.execute(
            "INSERT INTO certificates(title, total_cents, status, created_at, "
            "replaces_id) VALUES (?, ?, 'valid', ?, ?)",
            (cert["title"], total, now, certificate_id),
        )
        new_id = int(cur.lastrowid)
        conn.execute(
            "UPDATE certificates SET replaced_by_id = ? WHERE id = ?",
            (new_id, certificate_id),
        )
        for r in remaining:
            conn.execute(
                "INSERT INTO certificate_lines(certificate_id, donation_id, "
                "donor_name, project, amount_cents) VALUES (?, ?, ?, ?, ?)",
                (
                    new_id,
                    r["donation_id"],
                    r["donor_name"],
                    r["project"],
                    r["amount_cents"],
                ),
            )
            conn.execute(
                "INSERT INTO active_certificate_lines"
                "(donation_id, certificate_id) VALUES (?, ?)",
                (r["donation_id"], new_id),
            )
        return new_id
