import base64
from dataclasses import replace
from datetime import datetime, timezone
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch
import urllib.error
from zoneinfo import ZoneInfo

from quota_api import (CLAUDE_PROFILE_URL, CLAUDE_RESET_URL, PROVIDERS, ClaudeProfile, CredentialStore,
                       NoRedirect, Provider, QuotaError, atomic_json, dead_sign_in_code, request_json,
                       retry_seconds, token_record)
from quota_auth import account_id_from_token, claude_login, codex_login, pkce_challenge
from quota_model import (ResetBank, ResetKind, Snapshot, Window, WEEK, FIVE_HOURS, claude_plan,
                         claude_reset_bank, claude_reset_kind, codex_plan, countdown, parse_claude,
                         parse_codex, parse_reset_bank)
from quota_state import Reading, State


def epoch(value):
    return datetime.fromisoformat(value).timestamp()


class BudgetTests(unittest.TestCase):
    zone = ZoneInfo("America/Sao_Paulo")

    def test_matches_status_bar_end_of_today(self):
        now = epoch("2026-09-05T18:00:00-03:00")
        reset = now + 2*86400 + 15*3600 + 11*60
        window = Window("w", "Weekly", 16, reset, WEEK)
        self.assertEqual(window.budget(now, self.zone), 66)

    def test_budget_changes_at_local_midnight(self):
        reset = epoch("2026-09-08T09:00:00-03:00")
        window = Window("w", "Weekly", 16, reset, WEEK)
        before = epoch("2026-09-05T23:59:59-03:00")
        self.assertEqual(window.budget(before, self.zone), 66)
        self.assertEqual(window.budget(before + 1, self.zone), 80)

    def test_reset_today_caps_at_100(self):
        now = epoch("2026-09-05T12:00:00-03:00")
        w = Window("w", "Weekly", 80, now+3600, WEEK)
        self.assertEqual(w.budget(now, self.zone), 100)
        self.assertIsNone(w.budget(now+3600, self.zone))

    def test_dst_uses_next_calendar_midnight(self):
        zone = ZoneInfo("America/New_York")
        # This local calendar day is 23 hours long.
        now = epoch("2026-03-08T00:00:00-05:00")
        w = Window("w", "Weekly", 1, now+WEEK, WEEK)
        self.assertEqual(w.budget(now, zone), 14)  # 23/168, rounded
        midnight = epoch("2026-03-09T00:00:00-04:00")
        self.assertEqual(midnight - now, 23*3600)

    def test_no_budget_without_supported_duration_and_reset(self):
        now = epoch("2026-09-05T12:00:00Z")
        self.assertIsNone(Window("w", "Unknown", 3, now+3600, None).budget(now, self.zone))
        self.assertIsNone(Window("w", "Weekly", 3, None, WEEK).budget(now, self.zone))
        self.assertIn("awaiting", countdown(now, now))

    def test_five_hour_pace_moves_with_time_between_reads(self):
        start = epoch("2026-09-05T12:00:00Z")
        w = Window("h", "5-hour", 20, start + FIVE_HOURS, FIVE_HOURS)
        self.assertEqual(w.budget(start, self.zone), 0)
        self.assertEqual(w.budget(start + 2*3600, self.zone), 40)
        self.assertAlmostEqual(w.budget(start + 2*3600 + 15, self.zone), 40 + 1/12)

    def test_five_hour_boundaries_and_missing_reset(self):
        start = epoch("2026-09-05T12:00:00Z")
        w = Window("h", "5-hour", 20, start + FIVE_HOURS, FIVE_HOURS)
        self.assertEqual(w.budget(start - 60, self.zone), 0)
        self.assertGreater(w.budget(start + FIVE_HOURS - 1, self.zone), 99)
        self.assertLess(w.budget(start + FIVE_HOURS - 1, self.zone), 100)
        self.assertIsNone(w.budget(start + FIVE_HOURS, self.zone))
        self.assertIsNone(w.budget(start + FIVE_HOURS + 1, self.zone))
        self.assertIsNone(replace(w, resets_at=None).budget(start, self.zone))

    def test_five_hour_pace_is_independent_of_midnight_and_dst(self):
        # Spans the spring-forward transition; elapsed time is still 2.5 hours.
        start = epoch("2026-03-08T00:30:00-05:00")
        now = epoch("2026-03-08T04:00:00-04:00")
        w = Window("h", "5-hour", 20, start + FIVE_HOURS, FIVE_HOURS)
        for zone in (self.zone, ZoneInfo("America/New_York"), ZoneInfo("UTC")):
            self.assertEqual(w.budget(now, zone), 50)


class ParserTests(unittest.TestCase):
    def test_claude_fractional_percent_is_not_fraction(self):
        snapshot = parse_claude({"five_hour": {"utilization": .5, "resets_at": "2026-09-05T20:00:00Z"}}, 10)
        self.assertEqual(snapshot.windows[0].used, .5)
        self.assertEqual(snapshot.windows[0].label, "5-hour")

    def test_missing_is_not_zero(self):
        self.assertEqual(parse_claude({"five_hour": None}, 1).windows, ())
        with self.assertRaises(ValueError):
            parse_claude({"five_hour": {}}, 1)
        with self.assertRaises(ValueError):
            parse_claude({"error": "not a quota"}, 1)

    def test_claude_model_specific_weekly(self):
        snap = parse_claude({"seven_day_sonnet": {"utilization": 1, "resets_at": None}}, 1)
        self.assertEqual(snap.windows[0].seconds, WEEK)
        self.assertEqual(snap.windows[0].label, "Weekly / Sonnet")

    def test_claude_weekly_metadata_is_not_a_quota_window(self):
        # The live endpoint added seven_day_breakdown on 2026-09-15.
        # Metadata must neither reject real quotas nor become a fake meter.
        quotas = {
            "five_hour": {"utilization": 32},
            "seven_day": {"utilization": 7},
            "seven_day_sonnet": None,
            "limits": [{"kind": "weekly_scoped", "percent": 0,
                        "scope": {"model": {"display_name": "Fable"}}}],
        }
        expected = parse_claude(quotas, 1)
        for metadata in ({}, {"some_category": {"percent": 7}},
                         {"utilization": 99}, None):
            with self.subTest(metadata=metadata):
                self.assertEqual(parse_claude({**quotas,
                    "seven_day_breakdown": metadata,
                    "seven_day_future_metadata": metadata}, 1), expected)

    def test_claude_metadata_alone_is_not_a_successful_reading(self):
        for metadata in ({}, {"utilization": 99}, None):
            with self.subTest(metadata=metadata), self.assertRaises(ValueError):
                parse_claude({"seven_day_breakdown": metadata}, 1)

    def test_claude_known_weekly_meter_still_rejects_invalid_usage(self):
        for key in ("seven_day", "seven_day_sonnet", "seven_day_fable"):
            with self.subTest(key=key), self.assertRaises(ValueError):
                parse_claude({key: {}, "seven_day_breakdown": {}}, 1)

    def test_claude_new_model_is_discovered_from_scoped_limits(self):
        snap = parse_claude({"limits": [{"kind": "weekly_scoped", "percent": 4,
            "scope": {"model": {"display_name": "New Model"}}}]}, 1)
        self.assertEqual([(w.key, w.used) for w in snap.windows],
                         [("seven_day_new_model", 4)])

    def test_codex_weekly_primary_and_all_buckets(self):
        snap = parse_codex({"rateLimitsByLimitId": {
            "codex": {"primary": {"usedPercent": 57, "windowDurationMins": 10080, "resetsAt": 123}},
            "codex_bengalfox": {"primary": {"usedPercent": 0, "windowDurationMins": 300, "resetsAt": 123}},
        }, "rateLimits": {"primary": {"usedPercent": 99}}}, 10)
        self.assertEqual(len(snap.windows), 2)
        self.assertEqual(snap.windows[0].label, "Weekly")
        self.assertEqual(snap.windows[1].bucket, "Spark")
        self.assertEqual(snap.windows[1].used, 0)

    def test_claude_fable_scoped_weekly(self):
        now = epoch("2026-09-05T18:00:00-03:00")
        reset = "2026-09-08T12:00:00Z"
        snap = parse_claude({
            "five_hour": {"utilization": 10},
            "seven_day": {"utilization": 18, "resets_at": reset},
            "limits": [{"kind": "weekly_scoped", "percent": 5,
                        "resets_at": reset, "scope": {
                            "model": {"display_name": "Fable", "id": None},
                            "surface": None}}],
        }, now)
        self.assertEqual(len(snap.windows), 3)
        fable = snap.windows[2]
        self.assertEqual((fable.key, fable.label, fable.used),
                         ("seven_day_fable", "Fable / Weekly", 5))
        self.assertEqual(fable.resets_at, epoch(reset))
        self.assertEqual(fable.budget(now, BudgetTests.zone), 66)

    def test_claude_scoped_prefers_explicit_meter_without_duplicate(self):
        snap = parse_claude({
            "seven_day_fable": {"utilization": 9},
            "limits": [{"kind": "weekly_scoped", "percent": 0.5,
                        "scope": {"model": {"display_name": "Fable"}}}],
        }, 1)
        self.assertEqual(len(snap.windows), 1)
        self.assertEqual(snap.windows[0].used, 0.5)
        self.assertIsNone(snap.windows[0].budget(1, BudgetTests.zone))

    def test_claude_scoped_missing_percent_is_not_zero(self):
        for value in (None, -1, float("nan"), True):
            with self.subTest(value=value), self.assertRaises(ValueError):
                parse_claude({"limits": [{"kind": "weekly_scoped", "percent": value,
                    "scope": {"model": {"display_name": "Fable"}}}]}, 1)

    def test_codex_http_duration_and_extra_buckets(self):
        value = {"primary_window": {"used_percent": 0, "limit_window_seconds": WEEK, "reset_at": 123}}
        snap = parse_codex({"rate_limit": value, "additional_rate_limits": [{"limit_name": "Spark", "rate_limit": value}]}, 1)
        self.assertEqual([w.seconds for w in snap.windows], [WEEK, WEEK])

    def test_no_guessed_duration(self):
        snap = parse_codex({"rate_limit": {"primary_window": {"used_percent": 4, "reset_at": 123}}}, 1)
        self.assertEqual(snap.windows[0].label, "Window")
        self.assertIsNone(snap.windows[0].seconds)

    def test_reject_non_finite_usage(self):
        for used in [float("nan"), float("inf"), -1, True, "3"]:
            with self.subTest(used=used), self.assertRaises(ValueError):
                parse_claude({"five_hour": {"utilization": used}}, 1)


class ResetBankTests(unittest.TestCase):
    def test_authoritative_count_with_capped_details(self):
        bank = parse_reset_bank({"availableCount": 4, "credits": [
            {"status": "available", "expiresAt": 1000},
        ]})
        self.assertEqual(bank, ResetBank(4, 1000, False))

    def test_complete_details_choose_earliest_expiry(self):
        bank = parse_reset_bank({"availableCount": 3, "credits": [
            {"status": "available", "expiresAt": 2000},
            {"status": "available", "expiresAt": None},
            {"status": "available", "expiresAt": 1000},
        ]})
        self.assertEqual(bank, ResetBank(3, 1000, True))
        self.assertFalse(bank.needs_refresh(999))
        self.assertTrue(bank.needs_refresh(1000))
        self.assertEqual(bank.available_count, 3)  # No inferred redemption/expiry count.

    def test_count_only_and_zero_are_distinct_from_unavailable(self):
        self.assertEqual(parse_reset_bank({"availableCount": 2, "credits": None}), ResetBank(2))
        self.assertEqual(parse_reset_bank({"availableCount": 0, "credits": []}), ResetBank(0, None, True))
        for value in (None, {}, {"availableCount": -1}, {"availableCount": True},
                      {"availableCount": "3"}, {"availableCount": 1.5}):
            with self.subTest(value=value):
                self.assertIsNone(parse_reset_bank(value))

    def test_malformed_optional_data_keeps_ordinary_quotas(self):
        snap = parse_codex({"rateLimits": {"primary": {"usedPercent": 12}},
                           "rateLimitResetCredits": {"availableCount": "bad"}}, 10)
        self.assertEqual(snap.windows[0].used, 12)
        self.assertIsNone(snap.reset_bank)
        for row in (None, {"status": "redeemed", "expiresAt": 1000},
                    {"status": "available", "expiresAt": "bad"},
                    {"status": "available", "expiresAt": 1e100},
                    {"status": "available"}):
            with self.subTest(row=row):
                self.assertEqual(parse_reset_bank({"availableCount": 1, "credits": [row]}), ResetBank(1))

    def test_no_expiry_requires_complete_explicit_null_details(self):
        bank = parse_reset_bank({"availableCount": 1, "credits": [
            {"status": "available", "expiresAt": None},
        ]})
        self.assertEqual(bank, ResetBank(1, None, True))
        self.assertFalse(parse_reset_bank({"availableCount": 1, "credits": []}).details_complete)

    def test_snapshot_round_trip_strips_credit_identifiers(self):
        snap = parse_codex({"rateLimits": {}, "rateLimitResetCredits": {
            "availableCount": 1, "credits": [{"id": "test-private-id", "status": "available",
            "title": "test-private-title", "expiresAt": 1000}]}}, 10)
        encoded = snap.to_dict()
        self.assertNotIn("test-private", json.dumps(encoded))
        self.assertEqual(Snapshot.from_dict(encoded), snap)
        del encoded["reset_bank"]
        self.assertIsNone(Snapshot.from_dict(encoded).reset_bank)


def claude_grant(**changes):
    grant = {"id": "test-private-id", "label": "test-private-label", "resets_total": 1,
             "resets_left": 1, "starts_at": "1970-01-01T00:00:00+00:00",
             "ends_at": "1970-01-01T00:16:40+00:00",
             "clears": ["five_hour", "seven_day", "seven_day_overage_included"],
             "paused": False, "usable_now": True, "use_requires_limit": False,
             "percent_used": {"five_hour": 8}, "blocking": []}
    grant.update(changes)
    return grant


def claude_grants(*grants, eligible=True, reason=None):
    return {"eligible": eligible, "ineligible_reason": reason, "at_limit": False,
            "exhausted": [], "grants": list(grants), "next_grant_id": None}


class ClaudeResetGrantTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.home = Path(self.temp.name)
        self.addCleanup(self.temp.cleanup)

    def test_available_grants_count_and_expiry_by_kind(self):
        bank = claude_reset_bank(claude_grants(
            claude_grant(), claude_grant(resets_left=2, ends_at=None, clears=["five_hour"])), 10)
        self.assertEqual(bank, ResetBank(3, 1000, True, (ResetKind("session", 2), ResetKind("full", 1, 1000))))

    def test_weekly_and_fable_grants_as_the_server_reports_them(self):
        # Shape of a live read on 2026-11-13: Fable grants say type "full" but give back
        # weekly usage, which makes them Fable resets in Claude Code.
        weekly = claude_grant(type="weekly", gives_back_weekly=False, ends_at="2026-12-10T22:00:00+00:00",
                              clears=["seven_day", "seven_day_overage_included"])
        fable = claude_grant(type="full", gives_back_weekly=True, ends_at="2027-03-09T07:59:00+00:00",
                             clears=["seven_day_overage_included"])
        bank = claude_reset_bank(claude_grants(weekly, fable, fable), epoch("2026-11-13T16:00:00+00:00"))
        self.assertEqual(bank.available_count, 3)
        self.assertEqual(bank.next_expiry, epoch("2026-12-10T22:00:00+00:00"))
        self.assertEqual(bank.kinds, (ResetKind("weekly", 1, epoch("2026-12-10T22:00:00+00:00")),
                                      ResetKind("fable", 2, epoch("2027-03-09T07:59:00+00:00"))))

    def test_reset_kind_follows_claude_code(self):
        cases = [
            ({"gives_back_weekly": True, "type": "full", "clears": ["five_hour"]}, "fable"),
            ({"gives_back_weekly": "yes", "type": "weekly"}, "weekly"),
            ({"type": "session", "clears": ["seven_day"]}, "session"),
            ({"type": "other", "clears": ["five_hour"]}, "session"),
            ({"clears": ["seven_day", "seven_day_opus"]}, "weekly"),
            ({"clears": ["five_hour", "seven_day"]}, "full"),
            ({"clears": ["seven_day_fable", 3]}, "full"),  # Unrecognized meters are ignored.
            ({"clears": "five_hour"}, "full"),
            ({}, "full"),
        ]
        for grant, kind in cases:
            with self.subTest(grant=grant):
                self.assertEqual(claude_reset_kind(grant), kind)

    def test_unavailable_grants_are_not_counted(self):
        for grant in (claude_grant(paused=True), claude_grant(resets_left=0),
                      claude_grant(starts_at=500), claude_grant(ends_at=10)):
            with self.subTest(grant=grant):
                self.assertEqual(claude_reset_bank(claude_grants(grant), 10), ResetBank(0, None, True))

    def test_ineligible_account_is_zero_but_unevaluated_request_is_unknown(self):
        self.assertEqual(claude_reset_bank(claude_grants(eligible=False, reason="no_grant"), 10),
                         ResetBank(0, None, True))
        for reason in ("surface", "cli_version", "unavailable", "unknown", None, 3):
            with self.subTest(reason=reason):
                self.assertIsNone(claude_reset_bank(claude_grants(eligible=False, reason=reason), 10))

    def test_malformed_status_never_becomes_zero(self):
        for status in (None, {}, {"eligible": "yes"}, claude_grants(eligible=True) | {"grants": None},
                       claude_grants("bad"), claude_grants(claude_grant(resets_left=-1)),
                       claude_grants(claude_grant(resets_left=True)),
                       claude_grants(claude_grant(ends_at="bad")),
                       claude_grants(claude_grant(paused="no"))):
            with self.subTest(status=status):
                self.assertIsNone(claude_reset_bank(status, 10))

    def test_snapshot_round_trip_strips_grant_identifiers(self):
        snap = parse_claude({"five_hour": {"utilization": 3},
                             "cedar_ember": claude_grants(claude_grant())}, 10)
        encoded = snap.to_dict()
        self.assertNotIn("test-private", json.dumps(encoded))
        self.assertEqual(Snapshot.from_dict(encoded), snap)
        self.assertEqual(Snapshot.from_dict(json.loads(json.dumps(encoded))), snap)
        self.assertEqual(snap.reset_bank.kinds, (ResetKind("full", 1, 1000),))
        old = json.loads(json.dumps(encoded))  # Snapshots saved before kinds: a count, no split.
        del old["reset_bank"]["kinds"]
        old["reset_bank"]["clears"] = ["five_hour", "seven_day"]
        self.assertEqual(Snapshot.from_dict(old).reset_bank, ResetBank(1, 1000, True))

    def test_saved_split_must_be_consistent_or_is_dropped(self):
        good = {"available_count": 3, "next_expiry": 1000, "details_complete": True, "kinds": [
            {"kind": "weekly", "available_count": 1, "next_expiry": 1000},
            {"kind": "fable", "available_count": 2, "next_expiry": None}]}
        self.assertEqual(ResetBank.from_dict(good).kinds,
                         (ResetKind("weekly", 1, 1000), ResetKind("fable", 2)))
        bad_rows = [
            [{"kind": "weekly", "available_count": 1}],                                  # Sum is not 3.
            [{"kind": "fable", "available_count": 2}, {"kind": "weekly", "available_count": 1}],  # Order.
            [{"kind": "weekly", "available_count": 1}, {"kind": "weekly", "available_count": 2}],
            [{"kind": "monthly", "available_count": 3}],
            [{"kind": "weekly", "available_count": 0}, {"kind": "fable", "available_count": 3}],
            [{"kind": "fable", "available_count": True}],
            [{"kind": "fable", "available_count": 3, "next_expiry": "bad"}],
            "fable",
        ]
        for rows in bad_rows:
            with self.subTest(rows=rows):
                bank = ResetBank.from_dict(good | {"kinds": rows})
                self.assertEqual((bank.available_count, bank.kinds), (3, ()))

    def test_grants_ride_on_one_quota_request_every_ten_minutes(self):
        clock = [0]
        calls = []
        def request(url, **kw):
            if url == CLAUDE_PROFILE_URL:  # Another endpoint; calls lists usage reads.
                return {"organization": {}}
            calls.append(url)
            if url == CLAUDE_RESET_URL:
                self.assertTrue(kw["headers"]["User-Agent"].startswith("claude-cli/"))
                self.assertIn("(external, cli)", kw["headers"]["User-Agent"])
                return {"five_hour": {"utilization": 9}, "cedar_ember": claude_grants(
                    claude_grant(ends_at="2100-01-01T00:00:00+00:00"))}
            self.assertNotIn("User-Agent", kw["headers"])
            return {"five_hour": {"utilization": 7}, "cedar_ember": None}
        provider = Provider("claude", self.home, request)
        provider.reset_grants.monotonic = lambda: clock[0]
        provider.store.save({"access_token": "test-only"})
        snap = provider.fetch()
        self.assertEqual(calls, [CLAUDE_RESET_URL])  # Never a second, back-to-back request.
        self.assertEqual(snap.windows[0].used, 9)
        self.assertEqual(snap.reset_bank.available_count, 1)
        self.assertIsNone(snap.warning)
        clock[0] = 599
        snap = provider.fetch()
        self.assertEqual(calls[-1], PROVIDERS["claude"][0])
        self.assertEqual(snap.windows[0].used, 7)
        self.assertEqual(snap.reset_bank.available_count, 1)  # Retained between grant reads.
        clock[0] = 600
        provider.fetch()
        self.assertEqual(calls[-1], CLAUDE_RESET_URL)
        self.assertEqual(len(calls), 3)

    def test_failed_grant_read_falls_back_to_plain_quota_read(self):
        clock = [0]
        responses = [QuotaError("Provider rate limited (HTTP 429)", 429, 0),
                     {"five_hour": {"utilization": 7},
                      "cedar_ember": claude_grants(eligible=False, reason="surface")},
                     {"five_hour": {"utilization": 7},
                      "cedar_ember": claude_grants(eligible=False, reason="no_grant")}]
        calls = []
        def request(url, **kw):
            if url == CLAUDE_PROFILE_URL:
                return {"organization": {}}
            calls.append(url)
            if url != CLAUDE_RESET_URL:
                return {"five_hour": {"utilization": 7}, "cedar_ember": None}
            result = responses.pop(0)
            if isinstance(result, Exception):
                raise result
            return result
        provider = Provider("claude", self.home, request)
        provider.reset_grants.monotonic = lambda: clock[0]
        provider.store.save({"access_token": "test-only"})
        with self.assertRaises(QuotaError):
            provider.fetch()  # The poll backs off as for any quota failure.
        retried = provider.fetch()
        self.assertEqual(calls, [CLAUDE_RESET_URL, PROVIDERS["claude"][0]])
        self.assertEqual(retried.windows[0].used, 7)
        self.assertIsNone(retried.reset_bank)
        self.assertIn("429", retried.warning)
        clock[0] = 1199
        provider.fetch()
        self.assertEqual(calls.count(CLAUDE_RESET_URL), 1)  # Backed off to 20 minutes.
        clock[0] = 1200
        second = provider.fetch()
        self.assertEqual(second.windows[0].used, 7)
        self.assertIsNone(second.reset_bank)
        self.assertIn("surface", second.warning)
        clock[0] = 1200 + 2400
        third = provider.fetch()
        self.assertEqual(third.reset_bank, ResetBank(0, None, True))
        self.assertIsNone(third.warning)

    def test_expired_token_does_not_back_off_grants(self):
        provider = Provider("claude", self.home, lambda *a, **kw: {})
        with self.assertRaises(QuotaError):
            provider.reset_grants.read(Mock(side_effect=QuotaError("Sign-in expired", 401)), "x")
        self.assertEqual(provider.reset_grants.retry_at, 0)
        self.assertIsNone(provider.reset_grants.warning)


class PlanTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.home = Path(self.temp.name)
        self.addCleanup(self.temp.cleanup)

    def test_claude_plan_names_max_multiplier_from_rate_limit_tier(self):
        self.assertEqual(claude_plan("claude_max", "default_claude_max_20x"), "MAX 20×")
        self.assertEqual(claude_plan("claude_max", "default_claude_max_5x"), "MAX 5×")
        self.assertEqual(claude_plan("claude_max", None), "MAX")
        self.assertEqual(claude_plan("claude_pro", "default_claude_ai"), "PRO")
        self.assertEqual(claude_plan("claude_team", None), "TEAM")
        # Reported plans without a badge are "", not a guess.
        self.assertEqual(claude_plan("claude_pro", "default_claude_max_20x"), "PRO")
        self.assertEqual(claude_plan("claude_free", None), "")
        self.assertEqual(claude_plan(None, "default_claude_max_20x"), "")

    def test_claude_plan_prefers_the_server_display_name(self):
        # Since 2026-10-30 the profile names Max 20x "Ultra" while its tier is unchanged.
        self.assertEqual(claude_plan("claude_max", "default_claude_max_20x", "Ultra"), "ULTRA")
        self.assertEqual(claude_plan("claude_max", "default_claude_max_5x", "Max"), "MAX")
        self.assertEqual(claude_plan(None, None, "Pro+"), "PRO+")
        self.assertEqual(claude_plan("claude_max", None, "Max 2.0 Plus"), "MAX 2.0 PLUS")
        # Names Claude Code would reject fall back to the reported type and tier.
        for name in ("", " Ultra", "Ultra-", "Ultra\n", "U" * 41, "Ultra!", 7, None):
            with self.subTest(name=name):
                self.assertEqual(claude_plan("claude_max", "default_claude_max_20x", name), "MAX 20×")

    def test_codex_plan_distinguishes_unreported_from_unlabelled(self):
        self.assertEqual(codex_plan("pro"), "CHATGPT PRO")
        self.assertEqual(codex_plan("plus"), "CHATGPT PLUS")
        self.assertEqual(codex_plan("unknown"), "")
        self.assertEqual(codex_plan(7), "")
        self.assertIsNone(codex_plan(None))

    def test_codex_plan_comes_from_the_quota_response(self):
        http = parse_codex({"plan_type": "pro", "rate_limit": {}}, 1)
        server = parse_codex({"rateLimitsByLimitId": {"codex": {"planType": "plus"}}}, 1)
        single = parse_codex({"rateLimits": {"planType": "pro"}}, 1)
        absent = parse_codex({"rate_limit": {}}, 1)
        self.assertEqual([http.plan, server.plan, single.plan, absent.plan],
                         ["CHATGPT PRO", "CHATGPT PLUS", "CHATGPT PRO", None])

    def test_snapshot_round_trip_keeps_plan(self):
        for plan in ("MAX 20×", "", None):
            with self.subTest(plan=plan):
                snap = replace(parse_claude({"five_hour": {"utilization": 3}}, 10), plan=plan)
                self.assertEqual(Snapshot.from_dict(json.loads(json.dumps(snap.to_dict()))), snap)
        legacy = parse_claude({"five_hour": {"utilization": 3}}, 10).to_dict()
        del legacy["plan"]  # Snapshots saved before plans were read.
        self.assertIsNone(Snapshot.from_dict(legacy).plan)

    def test_profile_is_read_once_a_day_and_kept_through_failures(self):
        clock = [0]
        responses = [{"organization": {"organization_type": "claude_max",
                                       "rate_limit_tier": "default_claude_max_5x"}},
                     QuotaError("Provider request failed (HTTP 500)", 500),
                     {"organization": {"organization_type": "claude_max",
                                       "rate_limit_tier": "default_claude_max_20x",
                                       "plan_display_name": "Ultra"}}]
        calls = []
        def request(url, **kw):
            calls.append((url, kw["headers"]["Authorization"]))
            result = responses.pop(0)
            if isinstance(result, Exception):
                raise result
            return result
        profile = ClaudeProfile(monotonic=lambda: clock[0])
        self.assertEqual(profile.read(request, "t"), "MAX 5×")
        self.assertEqual(calls, [(CLAUDE_PROFILE_URL, "Bearer t")])
        clock[0] = 86399
        self.assertEqual(profile.read(request, "t"), "MAX 5×")
        self.assertEqual(len(calls), 1)
        clock[0] = 86400
        self.assertEqual(profile.read(request, "t"), "MAX 5×")  # Failed; last plan kept.
        clock[0] = 86400 + 599
        profile.read(request, "t")
        self.assertEqual(len(calls), 2)
        clock[0] = 86400 + 600
        self.assertEqual(profile.read(request, "t"), "ULTRA")  # The server's plan name wins.

    def test_profile_failure_never_blocks_quota(self):
        def request(url, **kw):
            if url == CLAUDE_PROFILE_URL:
                raise QuotaError("Access denied (HTTP 403)", 403)
            return {"five_hour": {"utilization": 7}}
        provider = Provider("claude", self.home, request)
        provider.store.save({"access_token": "test-only"})
        snap = provider.fetch()
        self.assertEqual(snap.windows[0].used, 7)
        self.assertIsNone(snap.plan)
        self.assertNotIn("403", snap.warning or "")  # Only the missing badge shows it.

    def test_unchanged_profile_shape_is_not_a_plan(self):
        profile = ClaudeProfile()
        self.assertIsNone(profile.read(lambda *a, **kw: {"organization": "x"}, "t"))
        self.assertGreater(profile.retry_at, 0)

    def test_state_keeps_plan_when_a_reading_omits_it(self):
        state = State("claude2", self.home)
        state.success(replace(parse_claude({"five_hour": {"utilization": 1}}, 10), plan="MAX 20×"))
        state.success(parse_claude({"five_hour": {"utilization": 2}}, 20))
        self.assertEqual(state.get().snapshot.plan, "MAX 20×")
        state.partial(parse_claude({"five_hour": {"utilization": 3}}, 30))
        self.assertEqual(state.get().snapshot.plan, "MAX 20×")
        state.success(replace(parse_claude({"five_hour": {"utilization": 4}}, 40), plan=""))
        self.assertEqual(state.get().snapshot.plan, "")  # A reported plan without a badge replaces it.
        self.assertEqual(State("claude2", self.home).get().snapshot.plan, "")


class StorageAndAuthTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.home = Path(self.temp.name)
        self.addCleanup(self.temp.cleanup)

    def test_private_atomic_save_and_cache_restore(self):
        store = CredentialStore("claude", self.home)
        with store.locked():
            store.save({"access_token": "test-only"})
        self.assertEqual(store.path.stat().st_mode & 0o777, 0o600)
        state = State("claude", self.home)
        snap = parse_claude({"five_hour": {"utilization": 4}}, 100)
        state.success(snap)
        state.failure("offline")
        self.assertEqual(state.get().snapshot, snap)
        self.assertTrue(state.get().stale(101, 600))
        self.assertTrue(State("claude", self.home).get().stale(101, 600))

    def test_invalid_cache_is_ignored(self):
        (self.home / "claude-snapshot.json").write_text('{"provider":"claude"}')
        self.assertIsNone(State("claude", self.home).get().snapshot)

    def test_expired_token_refresh_persisted_once(self):
        calls = []
        def request(url, **kw):
            calls.append((url, kw))
            if "oauth/token" in url:
                return {"access_token": "new", "refresh_token": "new-refresh", "expires_in": 3600}
            self.assertEqual(kw["headers"]["Authorization"], "Bearer new")
            return {"five_hour": {"utilization": 7}}
        provider = Provider("claude", self.home, request)
        provider.store.save({"access_token": "old", "refresh_token": "old-refresh", "expires_at": 1})
        self.assertEqual(provider.fetch().windows[0].used, 7)
        self.assertEqual(provider.store.read()["refresh_token"], "new-refresh")
        self.assertEqual(len(calls), 3)  # Token, usage, then profile with the new token.
        self.assertEqual(calls[2][0], CLAUDE_PROFILE_URL)

    def refresh_error(self, account, status, body):
        """The error shown when the token endpoint answers a refresh with this response."""
        failure = urllib.error.HTTPError("https://example.test", status, "", {}, io.BytesIO(body))
        provider = Provider(account, self.home)
        provider.store.save({"access_token": "old", "refresh_token": "old-refresh", "expires_at": 1})
        with patch("urllib.request.OpenerDirector.open", side_effect=failure) as opened:
            with self.assertRaises(QuotaError) as caught:
                provider.fetch()
        self.assertEqual(opened.call_count, 1)  # A dead sign-in is not retried within a fetch.
        self.assertEqual(provider.store.read()["refresh_token"], "old-refresh")
        return caught.exception

    def test_dead_sign_in_names_the_account_to_renew(self):
        for account, status, body in (
                ("claude2", 400, b'{"error":"invalid_grant","error_description":"Refresh token expired"}'),
                ("codex", 400, b'{"error":{"code":"refresh_token_reused","message":"secret"}}'),
                ("codex", 403, b'{"code":"refresh_token_invalidated"}'),
                ("codex", 401, b"not json")):
            with self.subTest(account=account, body=body):
                error = self.refresh_error(account, status, body)
                self.assertEqual(str(error), f"Sign-in expired: run quota_auth.py {account}")
                self.assertEqual(error.status, status)

    def test_recoverable_refresh_failure_does_not_ask_for_sign_in(self):
        for status, body, message in (
                (400, b'{"error":"invalid_request"}', "Provider request failed (HTTP 400)"),
                (429, b'{"error":{"type":"rate_limit_error"}}', "Provider rate limited (HTTP 429)"),
                (503, b"<html>", "Provider request failed (HTTP 503)")):
            with self.subTest(status=status):
                self.assertEqual(str(self.refresh_error("claude2", status, body)), message)

    def test_missing_refresh_token_names_the_account(self):
        provider = Provider("claude2", self.home, Mock())
        provider.store.save({"access_token": "old", "expires_at": 1})
        with self.assertRaisesRegex(QuotaError, "^Sign-in expired: run quota_auth.py claude2$"):
            provider.fetch()
        provider.request.assert_not_called()

    def test_error_body_yields_only_known_codes(self):
        self.assertEqual(dead_sign_in_code(b'{"error":"INVALID_GRANT"}'), "invalid_grant")
        for body in (b"", b"[]", b"null", b'{"error":null}', b'{"error":{"code":7}}', b'{"error":["invalid_grant"]}',
                     b'{"error":"token sk-secret rejected"}', b"\xff\xfe", b"[" * 65_536):
            with self.subTest(body=body[:40]):
                self.assertIsNone(dead_sign_in_code(body))

    def test_unreadable_error_body_keeps_the_status(self):
        failure = urllib.error.HTTPError("https://example.test", 502, "", {}, io.BytesIO())
        with patch.object(failure, "read", side_effect=TimeoutError), \
                patch("urllib.request.OpenerDirector.open", side_effect=failure):
            with self.assertRaisesRegex(QuotaError, r"^Provider request failed \(HTTP 502\)$") as caught:
                request_json("https://example.test")
        self.assertIsNone(caught.exception.code)

    def test_403_does_not_refresh(self):
        def request(url, **kw):
            raise QuotaError("denied", 403)
        provider = Provider("codex", self.home, request)
        provider.store.save({"access_token": "old", "refresh_token": "refresh"})
        with patch.object(provider, "refresh") as refresh:
            with self.assertRaises(QuotaError):
                provider.fetch()
            refresh.assert_not_called()

    def test_claude_fetch_accepts_weekly_breakdown_metadata(self):
        provider = Provider("claude", self.home, lambda *a, **kw: {
            "five_hour": {"utilization": 32},
            "seven_day": {"utilization": 7},
            "seven_day_breakdown": {},
        })
        provider.store.save({"access_token": "test-only"})
        state = State("claude", self.home)
        state.failure("Quota response changed; update collector")
        state.success(provider.fetch())
        self.assertIsNone(state.get().error)
        self.assertEqual([w.used for w in state.get().snapshot.windows], [32, 7])
        self.assertEqual(State("claude", self.home).get().snapshot,
                         state.get().snapshot)

    def test_401_retries_only_once(self):
        provider = Provider("codex", self.home, lambda *a, **kw: (_ for _ in ()).throw(QuotaError("bad", 401)))
        provider.store.save({"access_token": "old", "refresh_token": "refresh"})
        with patch.object(provider, "refresh", return_value={"access_token": "new"}) as refresh:
            with self.assertRaises(QuotaError):
                provider.fetch()
            self.assertEqual(refresh.call_count, 1)

    def test_retry_after_both_formats(self):
        self.assertEqual(retry_seconds("120", 0), 120)
        self.assertEqual(retry_seconds("Thu, 01 Jan 1970 00:02:00 GMT", 0), 120)
        self.assertEqual(retry_seconds("invalid", 0), 0)

    def test_pkce_rfc7636_vector(self):
        self.assertEqual(pkce_challenge("dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk"),
                         "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM")

    def test_state_mismatch_never_exchanges_code(self):
        with patch("sys.stdout", new=io.StringIO()), patch("quota_auth.request_json") as request:
            with self.assertRaises(QuotaError):
                claude_login(request=request, prompt=lambda _: "code#wrong")
            request.assert_not_called()

    def test_device_login_pending_then_exchange(self):
        calls = []
        def request(url, **kw):
            calls.append(url)
            if url.endswith("usercode"):
                return {"device_auth_id": "test", "user_code": "TEST", "interval": "5"}
            if url.endswith("deviceauth/token"):
                if len(calls) == 2:
                    raise QuotaError("pending", 403)
                return {"authorization_code": "code", "code_verifier": "verifier"}
            self.assertTrue(kw["form"])
            return {"access_token": "token", "refresh_token": "refresh", "expires_in": 3600}
        with patch("sys.stdout", new=io.StringIO()):
            result = codex_login(request=request, sleep=lambda _: None)
        self.assertEqual(result["refresh_token"], "refresh")
        self.assertEqual(len(calls), 4)


if __name__ == "__main__":
    unittest.main()
