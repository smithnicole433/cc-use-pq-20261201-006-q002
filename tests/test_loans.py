from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

from lessonpass import archive, desk
from lessonpass.protocol import Problem

from support import DeskCase, NEXT_PIN, OTHER, PASSWORDS, PIN, SITE

GUEST = "guest01"
HOST_CLERK = "host01"


class LoanDesk(DeskCase):
    def staff(self, username, role, site=SITE, password="sample neighbor phrase"):
        self.owner.call("staff/create", username=username, name="邻近点人员", password=password)
        self.owner.call("staff/assign", username=username, site=site, role=role)
        token = self.api.call("staff/login", username=username, password=password)["staff_session"]
        return self.api.as_staff(token)

    def open_loan(self, username, *, site=SITE, kind="initial", start=None, length=3600):
        now = self.lab.clock.tick
        begins = start if start is not None else now
        return self.owner.call(
            "loans/create", username=username, site=site, kind=kind,
            starts_at=begins, ends_at=begins + length,
        )

    def make_guest(self):
        return self.staff(GUEST, "reviewer", site=OTHER)

    def make_host_clerk(self):
        return self.staff(HOST_CLERK, "clerk", site=SITE)


class LoanScoping(LoanDesk):
    def test_loan_only_opens_matching_kind_at_host_site(self):
        guest = self.make_guest()
        terminal, device = self.terminal()
        member = self.member()
        # 未开通借调：对接收站没有任何权限
        self.error("outside_scope", guest, "permits/list", site=SITE)
        self.error("outside_scope", guest, "roster/list", site=SITE)
        record = self.open_loan(GUEST, kind="initial")
        ticket = self.submit(member, terminal, "initial")
        # 借调只给队列与复核，不给名册、终端等其他值班能力
        self.error("outside_scope", guest, "roster/list", site=SITE)
        self.error("outside_scope", guest, "sites/workload", site=SITE)
        queue = guest.call("permits/list", site=SITE)
        self.assertEqual([ticket["permit_id"]], [row["permit_id"] for row in queue["permits"]])
        voucher = guest.call("permits/approve", site=SITE, permit_id=ticket["permit_id"])
        self.assertEqual("approved", voucher["state"])
        self.collect(device, member, voucher)
        # 非借调事项（补发）仍无权复核
        recovery = self.submit(member, terminal, "recovery")
        self.error("outside_scope", guest, "permits/approve", site=SITE, permit_id=recovery["permit_id"])
        self.assertTrue(record["active"])

    def test_loan_window_is_evaluated_at_confirmation_time(self):
        guest = self.make_guest()
        terminal, device = self.terminal()
        member = self.member()
        future = self.lab.clock.tick + 600
        self.open_loan(GUEST, kind="initial", start=future, length=1800)
        ticket = self.submit(member, terminal)
        self.error("outside_scope", guest, "permits/approve", site=SITE, permit_id=ticket["permit_id"])
        self.error("outside_scope", guest, "permits/list", site=SITE)
        self.lab.clock.advance(600)
        voucher = guest.call("permits/approve", site=SITE, permit_id=ticket["permit_id"])
        self.collect(device, member, voucher)
        # 已登录的工作人员在资格到期后立即失去借调能力，但账号会话仍可办理原点职责
        self.lab.clock.advance(1800)
        self.assertEqual(guest.call("staff/profile")["username"], GUEST)
        later = self.submit(self.member(), terminal)
        self.error("outside_scope", guest, "permits/approve", site=SITE, permit_id=later["permit_id"])
        self.error("outside_scope", guest, "permits/list", site=SITE)
        # 原点的永久角色不受借调到期影响
        self.assertEqual([], guest.call("permits/list", site=OTHER)["permits"])

    def test_borrower_cannot_review_own_application(self):
        host = self.make_host_clerk()
        terminal, _ = self.terminal()
        member = self.member()
        self.open_loan(HOST_CLERK, kind="initial")
        own = host.call(
            "permits/create", site=SITE, terminal_id=terminal["terminal_id"],
            member_id=member["member_id"], kind="initial", reason="本人经办",
        )
        self.error("separate_reviewer_required", host, "permits/approve",
                   site=SITE, permit_id=own["permit_id"])

    def test_early_ending_revokes_unclaimed_codes_but_keeps_claimed_and_independent(self):
        guest = self.make_guest()
        local = self.review
        terminal, device = self.terminal()
        first = self.member()
        second = self.member()
        third = self.member()
        loan_record = self.open_loan(GUEST)
        guest_voucher = guest.call(
            "permits/approve", site=SITE, permit_id=self.submit(first, terminal)["permit_id"])
        independent = local.call(
            "permits/approve", site=SITE, permit_id=self.submit(second, terminal)["permit_id"])
        pending = guest.call(
            "permits/approve", site=SITE, permit_id=self.submit(third, terminal)["permit_id"])
        # 先领用一张由借调批准的码
        self.collect(device, first, guest_voucher)
        ended = self.owner.call("loans/end", loan_id=loan_record["loan_id"], reason="周末报名结束")
        self.assertFalse(ended["active"])
        # 由借调形成但尚未领用的码立即停止
        self.error("identity_unavailable", device, "member/collect", code=pending["pickup_code"],
                   badge=third["badge"], next_pin=PIN)
        cancelled = self.review.call("permits/list", site=SITE, state="cancelled")["permits"]
        self.assertIn(pending["permit_id"], [row["permit_id"] for row in cancelled])
        # 已领用的口令仍可登录；本地正式复核员的独立授权与未领用码不受交班影响
        self.error("identity_unavailable", device, "member/collect", code=guest_voucher["pickup_code"],
                   badge=first["badge"], next_pin=NEXT_PIN)
        seat, _ = self.login(device, first)
        self.assertEqual(seat.call("member/profile")["member_id"], first["member_id"])
        seat.call("member/logout")
        self.collect(device, second, independent)
        # 已结束的借调不能再复核，重复结束保持幂等
        again = self.owner.call("loans/end", loan_id=loan_record["loan_id"], reason="重复请求")
        self.assertEqual(ended["ended_at"], again["ended_at"])
        new_ticket = self.submit(self.member(), terminal)
        self.error("outside_scope", guest, "permits/approve", site=SITE,
                   permit_id=new_ticket["permit_id"])

    def test_natural_expiry_keeps_codes_within_pickup_window(self):
        guest = self.make_guest()
        terminal, device = self.terminal()
        member = self.member()
        self.open_loan(GUEST, length=120)
        voucher = guest.call(
            "permits/approve", site=SITE, permit_id=self.submit(member, terminal)["permit_id"])
        self.lab.clock.advance(120)
        # 正常交班（资格自然到期）不取消批准过且仍在领取期的码
        self.collect(device, member, voucher)
        seat, _ = self.login(device, member)
        self.assertEqual(seat.call("member/profile")["member_id"], member["member_id"])

    def test_approval_never_extends_application_deadline(self):
        guest = self.make_guest()
        terminal, _ = self.terminal()
        member = self.member()
        self.open_loan(GUEST)
        ticket = self.submit(member, terminal)
        self.lab.clock.advance(desk.REQUEST_AGE - 60)
        voucher = guest.call("permits/approve", site=SITE, permit_id=ticket["permit_id"])
        # 复核后领取码窗口固定 10 分钟，与剩余申请期限无关
        self.assertEqual(self.lab.clock.tick + desk.PICKUP_AGE, voucher["expires_at"])

    def test_approval_records_which_qualification_was_used(self):
        guest = self.make_guest()
        terminal, _ = self.terminal()
        member = self.member()
        record = self.open_loan(GUEST)
        ticket = self.submit(member, terminal)
        guest.call("permits/approve", site=SITE, permit_id=ticket["permit_id"])
        events = self.owner.call("audit/list", site=SITE, subject=member["member_id"])["events"]
        approved = next(event for event in events if event["action"] == "permit_approved")
        self.assertEqual("loan", approved["detail"]["review_basis"])
        self.assertEqual(record["loan_id"], approved["detail"]["review_loan_id"])
        with self.lab.store.transaction() as tx:
            stored = tx.one("SELECT review_loan_id, reviewed_by FROM permit WHERE permit_id=?",
                            (ticket["permit_id"],))
        self.assertEqual(record["loan_id"], stored["review_loan_id"])
        self.assertEqual(GUEST, stored["reviewed_by"])
        # 本地正式复核员走独立授权，不挂借调
        local_ticket = self.submit(self.member(), terminal)
        self.review.call("permits/approve", site=SITE, permit_id=local_ticket["permit_id"])
        local_events = self.review.call("audit/list", site=SITE)["events"]
        local_approval = next(
            event for event in reversed(local_events)
            if event["action"] == "permit_approved"
            and event["detail"]["permit_id"] == local_ticket["permit_id"]
        )
        self.assertEqual("assignment", local_approval["detail"]["review_basis"])
        self.assertIsNone(local_approval["detail"]["review_loan_id"])

    def test_loan_crud_validation_and_listing(self):
        guest = self.make_guest()
        self.error("outside_scope", guest, "loans/list")
        now = self.lab.clock.tick
        record = self.owner.call(
            "loans/create", username=GUEST, site=SITE, kind="initial",
            starts_at=now, ends_at=now + 600)
        self.error("loan_already_active", self.owner, "loans/create", username=GUEST, site=SITE,
                   kind="initial", starts_at=now, ends_at=now + 900)
        # 不同事项可以并行
        recovery_loan = self.owner.call(
            "loans/create", username=GUEST, site=SITE, kind="recovery",
            starts_at=now, ends_at=now + 600)
        self.error("loan_window_invalid", self.owner, "loans/create", username=GUEST, site=SITE,
                   kind="initial", starts_at=now - 1, ends_at=now)
        self.error("not_found", self.owner, "loans/create", username="nobody", site=SITE,
                   kind="initial", starts_at=now, ends_at=now + 10)
        self.error("not_found", self.owner, "loans/end", loan_id="f" * 32, reason="x")
        page = self.owner.call("loans/list", site=SITE, active=True)
        self.assertEqual(
            {record["loan_id"], recovery_loan["loan_id"]},
            {row["loan_id"] for row in page["loans"]},
        )
        self.owner.call("loans/end", loan_id=record["loan_id"], reason="提前结束")
        active = self.owner.call("loans/list", username=GUEST, active=True)["loans"]
        self.assertEqual([recovery_loan["loan_id"]], [row["loan_id"] for row in active])
        history = self.owner.call("loans/list", site=SITE, active=False)["loans"]
        self.assertEqual([record["loan_id"]], [row["loan_id"] for row in history])

    def test_queue_kind_filter_hides_other_matters(self):
        guest = self.make_guest()
        terminal, device = self.terminal()
        initial_member = self.member()
        recovery_member = self.activate(terminal, device)
        self.open_loan(GUEST, kind="initial")
        initial_ticket = self.submit(initial_member, terminal, "initial")
        recovery_ticket = self.submit(recovery_member, terminal, "recovery")
        ids = {row["permit_id"] for row in guest.call("permits/list", site=SITE)["permits"]}
        self.assertIn(initial_ticket["permit_id"], ids)
        self.assertNotIn(recovery_ticket["permit_id"], ids)
        # 历史队列同样只暴露借调事项，借调人看不到无权复核的补发记录
        history = guest.call("permits/list", site=SITE, state="submitted")["permits"]
        self.assertTrue(all(row["kind"] == "initial" for row in history))
        self.assertNotIn(recovery_ticket["permit_id"], {row["permit_id"] for row in history})

    def test_ending_loan_while_pickup_in_flight_has_one_consistent_outcome(self):
        guest = self.make_guest()
        terminal, device = self.terminal()
        member = self.member()
        record = self.open_loan(GUEST)
        voucher = guest.call(
            "permits/approve", site=SITE, permit_id=self.submit(member, terminal)["permit_id"])
        start = Barrier(2)

        def revoke():
            start.wait(timeout=3)
            return self.owner.call("loans/end", loan_id=record["loan_id"], reason="撤回借调")

        def claim():
            start.wait(timeout=3)
            try:
                return self.collect(device, member, voucher)
            except Problem as error:
                return error.code

        with ThreadPoolExecutor(2) as pool:
            revoke_job = pool.submit(revoke)
            claim_job = pool.submit(claim)
            results = [revoke_job.result(timeout=6), claim_job.result(timeout=6)]
        with self.lab.store.transaction() as tx:
            state = tx.one("SELECT state FROM permit WHERE permit_id=?",
                           (voucher["permit_id"],))["state"]
            epoch = tx.one("SELECT epoch FROM member WHERE member_id=?",
                           (member["member_id"],))["epoch"]
        if state == "collected":
            self.assertEqual(1, epoch)
            self.assertIsInstance(results[1], dict)
        else:
            self.assertEqual("cancelled", state)
            self.assertEqual(0, epoch)
            self.assertEqual("identity_unavailable", results[1])

    def test_loan_creation_and_ending_are_audited(self):
        self.make_guest()
        record = self.open_loan(GUEST)
        self.owner.call("loans/end", loan_id=record["loan_id"], reason="报名高峰结束")
        actions = [event["action"] for event in self.owner.call("audit/list", site=SITE)["events"]]
        self.assertIn("staff_loan_created", actions)
        self.assertIn("staff_loan_ended", actions)


class LoanMigration(LoanDesk):
    def test_v1_database_gains_loan_tables_without_losing_history(self):
        import sqlite3
        from pathlib import Path

        from lessonpass import directory
        from lessonpass.storage import Store

        schema_path = Path(__file__).resolve().parents[1] / "lessonpass" / "schema.sql"
        legacy = schema_path.read_text(encoding="utf-8")
        legacy = legacy.replace("    review_loan_id TEXT REFERENCES staff_loan(loan_id),\n", "")
        start = legacy.index("CREATE TABLE IF NOT EXISTS staff_loan")
        end = legacy.index("CREATE TABLE IF NOT EXISTS member", start)
        legacy = legacy[:start] + legacy[end:]
        legacy_db = self.root / "legacy.sqlite"
        connection = sqlite3.connect(legacy_db)
        try:
            connection.executescript(legacy)
            connection.execute("PRAGMA user_version = 1")
            connection.commit()
        finally:
            connection.close()
        migrated = Store(legacy_db, self.lab.secrets, self.lab.clock)
        migrated.initialize()
        with migrated.transaction() as tx:
            directory.bootstrap(tx, "owner", "合成管理员", PASSWORDS["owner"])
        self.lab.store = migrated
        self.lab.service.store = migrated
        # 迁移后重新登录，并在空历史库中建立站点和工作人员账号
        self.owner = self.api.as_staff(self.lab.login(self.api, "owner"))
        for row in self.lab.fixture["sites"]:
            self.owner.call("sites/create", **row)
        for row in self.lab.fixture["staff"]:
            self.owner.call("staff/create", username=row["username"], name=row["name"],
                            password=PASSWORDS[row["username"]])
            for site in self.lab.fixture["sites"]:
                self.owner.call("staff/assign", username=row["username"], site=site["site"],
                                role=row["role"])
        self.review = self.api.as_staff(self.lab.login(self.api, "review01"))
        self.clerk = self.api.as_staff(self.lab.login(self.api, "clerk01"))
        member = self.member()
        guest = self.staff(GUEST, "reviewer", site=OTHER)
        terminal, device = self.terminal()
        record = self.open_loan(GUEST)
        voucher = guest.call(
            "permits/approve", site=SITE, permit_id=self.submit(member, terminal)["permit_id"])
        self.collect(device, member, voucher)
        with migrated.transaction() as tx:
            self.assertEqual(
                record["loan_id"],
                tx.one("SELECT review_loan_id FROM permit WHERE permit_id=?",
                       (voucher["permit_id"],))["review_loan_id"],
            )
            self.assertEqual(2, tx.execute("PRAGMA user_version").fetchone()[0])


class LoanRecovery(LoanDesk):
    def test_restore_quarantines_live_loans_and_their_unclaimed_codes(self):
        guest = self.make_guest()
        terminal, _ = self.terminal()
        member = self.member()
        record = self.open_loan(GUEST)
        voucher = guest.call(
            "permits/approve", site=SITE, permit_id=self.submit(member, terminal)["permit_id"])
        snapshot = self.root / "snapshot.sqlite"
        archive.backup(self.lab.store, snapshot)
        recovered = self.root / "recovered.sqlite"
        report = archive.restore(
            snapshot, recovered, self.lab.secrets, "rotated owner phrase 9",
            clock=self.lab.clock,
        )
        self.assertEqual(1, report["staff_loans_ended"])
        from lessonpass.storage import Store
        from lessonpass.operations import Service
        from support import LocalClient
        restored_store = Store(recovered, self.lab.secrets, self.lab.clock)
        with restored_store.transaction() as tx:
            loan = tx.one("SELECT * FROM staff_loan WHERE loan_id=?", (record["loan_id"],))
            self.assertIsNotNone(loan["ended_at"])
            permit = tx.one("SELECT state FROM permit WHERE permit_id=?", (voucher["permit_id"],))
            self.assertEqual("cancelled", permit["state"])
        api = LocalClient(Service(restored_store))
        self.error("identity_unavailable", api, "staff/login",
                   username="owner", password=PASSWORDS["owner"])
