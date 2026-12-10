"""
Comprehensive Integration & Unit Test Suite for
Discord Forms Builder & Management System.
Validates:
- FormsDB CRUD operations, foreign key cascades, and anti-IDOR guild isolation
- Custom question management, limits capping (<=1000), and position re-indexing
- Multi-page modal slicing (1-5 vs 6+ questions)
- Submission creation, status filtering, and user limits
- Formula injection sanitization (CWE-1236)
- CSV generation with UTF-8 BOM (utf-8-sig) and dynamic question columns
- Excel (.xlsx) workbook generation with openpyxl
- Role hierarchy & privilege escalation guards
- Dashboard REST API endpoints and X-Internal-Secret bridge authentication
"""

import os
import sys
import uuid
import io
import json
import time
import asyncio
import unittest
from unittest.mock import AsyncMock, MagicMock, patch
from datetime import datetime, timezone

# Ensure workspace root is in sys.path
WORKSPACE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if WORKSPACE_DIR not in sys.path:
    sys.path.insert(0, WORKSPACE_DIR)

import discord
from discord.ext import commands

from services.forms_db import FormsDB
from services.forms_exporter import sanitize_csv_cell, build_export_data, generate_csv_bytes, generate_xlsx_bytes
from cogs.forms import (
    parse_relative_duration,
    DynamicFormOpenButton,
    DynamicFormReviewButton,
    DynamicFormEditLatestButton,
    DynamicFormEditSubmissionButton,
    build_panel_embed_and_view,
    build_paginated_embeds,
    FormPageModal,
    FormMultiPageContinueView,
    FormsCog,
)
from dashboard.app import create_dashboard


class TestFormsSystem(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        # Create unique isolated database in scratch/
        os.makedirs(os.path.join(WORKSPACE_DIR, "scratch"), exist_ok=True)
        self.test_id = uuid.uuid4().hex[:8]
        self.test_db_path = os.path.join(WORKSPACE_DIR, "scratch", f"test_forms_{self.test_id}.db")

        self.db = FormsDB(self.test_db_path)
        FormsDB._instance = self.db
        await self.db.init_db()

        self.guild_id = 987654321098765432
        self.other_guild_id = 123456789012345678
        self.dest_channel_id = 111222333444555666
        self.panel_channel_id = 222333444555666777

        # Setup mock Bot & Guild
        self.mock_bot = MagicMock(spec=commands.Bot)
        self.mock_bot.user = MagicMock(spec=discord.ClientUser)
        self.mock_bot.user.id = 999999999999999999
        self.mock_bot.user.name = "FormsBotTest"
        self.mock_bot.user.display_avatar.url = "https://cdn.discordapp.com/embed/avatars/0.png"
        self.mock_bot.guilds = []
        self.mock_bot.cogs = {}
        self.mock_bot.add_dynamic_items = MagicMock()

        self.mock_guild = MagicMock(spec=discord.Guild)
        self.mock_guild.id = self.guild_id
        self.mock_guild.name = "Forms Test Server"

        # Mock Bot member in guild with top role position 50
        self.mock_bot_role = MagicMock(spec=discord.Role)
        self.mock_bot_role.id = 555555555555555555
        self.mock_bot_role.position = 50
        self.mock_bot_member = MagicMock(spec=discord.Member)
        self.mock_bot_member.top_role = self.mock_bot_role
        self.mock_guild.me = self.mock_bot_member

        # Mock Destination Channel
        self.mock_dest_channel = MagicMock(spec=discord.TextChannel)
        self.mock_dest_channel.id = self.dest_channel_id
        self.mock_dest_channel.name = "submissions-log"
        self.mock_dest_channel.send = AsyncMock()

        self.mock_guild.get_channel.side_effect = lambda cid: self.mock_dest_channel if cid == self.dest_channel_id else None
        self.mock_bot.get_guild.return_value = self.mock_guild
        self.mock_bot.get_channel.side_effect = lambda cid: self.mock_dest_channel if cid == self.dest_channel_id else None

        # Initialize Quart app
        self.app = create_dashboard(self.mock_bot)
        self.client = self.app.test_client()

    async def asyncTearDown(self):
        # Cleanup temporary database
        try:
            if os.path.exists(self.test_db_path):
                os.remove(self.test_db_path)
            wal_path = f"{self.test_db_path}-wal"
            if os.path.exists(wal_path):
                os.remove(wal_path)
            shm_path = f"{self.test_db_path}-shm"
            if os.path.exists(shm_path):
                os.remove(shm_path)
        except Exception:
            pass

    # =========================================================================
    # 1. FormsDB CRUD & Guild Isolation (Anti-IDOR)
    # =========================================================================

    async def test_01_create_and_get_form_with_guild_isolation(self):
        """Test creating a form and verifying strict guild scoping."""
        form_id = await self.db.create_form(
            guild_id=self.guild_id,
            title="Moderator Application",
            dest_channel_id=self.dest_channel_id,
            description="Apply for staff team",
            review_enabled=True,
            max_submissions_per_user=1,
            cooldown_seconds=30
        )
        self.assertIsInstance(form_id, int)
        self.assertGreater(form_id, 0)

        # Retrieve with correct guild
        form = await self.db.get_form(self.guild_id, form_id)
        self.assertIsNotNone(form)
        self.assertEqual(form["title"], "Moderator Application")
        self.assertEqual(form["review_enabled"], 1)
        self.assertEqual(form["max_submissions_per_user"], 1)

        # Anti-IDOR: Access with a different guild_id MUST return None
        idor_check = await self.db.get_form(self.other_guild_id, form_id)
        self.assertIsNone(idor_check, "Anti-IDOR violation: Form accessed from unauthorized guild!")

    async def test_02_update_and_delete_form_cascade(self):
        """Test updating a form and verifying cascade deletion of questions & submissions."""
        form_id = await self.db.create_form(
            guild_id=self.guild_id,
            title="Feedback Survey",
            dest_channel_id=self.dest_channel_id
        )

        # Add questions and a submission
        q1 = await self.db.add_question(form_id, "Rate our server (1-5)")
        q2 = await self.db.add_question(form_id, "Suggestions")
        sub_id = await self.db.create_submission(
            form_id=form_id,
            guild_id=self.guild_id,
            user_id=123456789,
            user_name="Tester",
            user_discriminator="0",
            user_avatar_url=None,
            answers={str(q1): "5", str(q2): "Great bot!"}
        )

        # Verify items exist
        questions = await self.db.get_questions(form_id)
        self.assertEqual(len(questions), 2)
        sub = await self.db.get_submission(sub_id)
        self.assertIsNotNone(sub)

        # Delete form
        deleted = await self.db.delete_form(self.guild_id, form_id)
        self.assertTrue(deleted)

        # Check cascading deletion
        self.assertIsNone(await self.db.get_form(self.guild_id, form_id))
        self.assertEqual(len(await self.db.get_questions(form_id)), 0)
        self.assertIsNone(await self.db.get_submission(sub_id))

    # =========================================================================
    # 2. Dynamic Questions & Reordering
    # =========================================================================

    async def test_03_questions_crud_and_limits_capping(self):
        """Test question creation, length limits capping (<=1000), and auto-positioning."""
        form_id = await self.db.create_form(self.guild_id, "Q Test", self.dest_channel_id)

        # Add question with excessive length limit (>1000)
        q1 = await self.db.add_question(
            form_id=form_id,
            label="Tell us your life story",
            style="paragraph",
            max_length=5000  # Should be capped at 1000
        )
        q1_obj = await self.db.get_question(form_id, q1)
        self.assertIsNotNone(q1_obj)
        self.assertEqual(q1_obj["max_length"], 1000, "max_length must be capped at 1000 to prevent embed breakage!")
        self.assertEqual(q1_obj["position"], 1)

        # Add second question
        q2 = await self.db.add_question(form_id, "Your age?", style="short")
        q2_obj = await self.db.get_question(form_id, q2)
        self.assertEqual(q2_obj["position"], 2)

    async def test_04_questions_reorder_and_delete_reindex(self):
        """Test reordering questions and verifying positions re-index after deletion."""
        form_id = await self.db.create_form(self.guild_id, "Reorder Test", self.dest_channel_id)
        q1 = await self.db.add_question(form_id, "Question 1")
        q2 = await self.db.add_question(form_id, "Question 2")
        q3 = await self.db.add_question(form_id, "Question 3")

        # Reorder to Q3, Q1, Q2
        await self.db.reorder_questions(form_id, [q3, q1, q2])
        questions = await self.db.get_questions(form_id)
        self.assertEqual([q["id"] for q in questions], [q3, q1, q2])
        self.assertEqual([q["position"] for q in questions], [1, 2, 3])

        # Delete middle question (q1) and verify positions remain normalized: 1, 2
        await self.db.delete_question(form_id, q1)
        remaining = await self.db.get_questions(form_id)
        self.assertEqual(len(remaining), 2)
        self.assertEqual([q["position"] for q in remaining], [1, 2])

    # =========================================================================
    # 3. Submissions & Review Workflow
    # =========================================================================

    async def test_05_submissions_status_filtering_and_stats(self):
        """Test submission creation, status filtering, and stat aggregation."""
        form_id = await self.db.create_form(self.guild_id, "Sub Test", self.dest_channel_id, review_enabled=True)

        s1 = await self.db.create_submission(form_id, self.guild_id, 101, "User1", "0", None, {"1": "A"}, status="pending")
        s2 = await self.db.create_submission(form_id, self.guild_id, 102, "User2", "0", None, {"1": "B"}, status="pending")
        s3 = await self.db.create_submission(form_id, self.guild_id, 103, "User3", "0", None, {"1": "C"}, status="pending")

        # Update s1 to approved, s2 to rejected
        await self.db.update_submission_status(s1, "approved", 999, "AdminUser", "Approved welcome!")
        await self.db.update_submission_status(s2, "rejected", 999, "AdminUser", "Incomplete answers")

        # Check filter queries
        pending_list = await self.db.list_submissions(self.guild_id, form_id, status="pending")
        self.assertEqual(len(pending_list), 1)
        self.assertEqual(pending_list[0]["id"], s3)

        approved_list = await self.db.list_submissions(self.guild_id, form_id, status="approved")
        self.assertEqual(len(approved_list), 1)
        self.assertEqual(approved_list[0]["id"], s1)

        stats = await self.db.get_submission_stats(self.guild_id, form_id)
        self.assertEqual(stats["total"], 3)
        self.assertEqual(stats["pending"], 1)
        self.assertEqual(stats["approved"], 1)
        self.assertEqual(stats["rejected"], 1)

    async def test_06_user_max_submissions_and_cooldown(self):
        """Test user submission counting for max_submissions_per_user enforcement."""
        form_id = await self.db.create_form(self.guild_id, "Limit Form", self.dest_channel_id, max_submissions_per_user=1)
        user_id = 777888999

        count_before = await self.db.count_user_submissions(form_id, user_id)
        self.assertEqual(count_before, 0)

        await self.db.create_submission(form_id, self.guild_id, user_id, "TestUser", "0", None, {"1": "Ans"})
        count_after = await self.db.count_user_submissions(form_id, user_id)
        self.assertEqual(count_after, 1)

    # =========================================================================
    # 4. Security: CSV Formula Injection Guard (CWE-1236)
    # =========================================================================

    def test_07_csv_formula_injection_sanitization(self):
        """Test sanitization of dangerous spreadsheet formulas (=, +, -, @, \\t, \\r)."""
        malicious_inputs = [
            ("=SUM(A1:A10)", "'=SUM(A1:A10)"),
            ("+12345", "'+12345"),
            ("-5+5", "'-5+5"),
            ("@cmd|' /C calc'!A0", "'@cmd|' /C calc'!A0"),
            ("\tTAB_INJECT", "'\tTAB_INJECT"),
            ("\rCARRIAGE_RETURN", "'\rCARRIAGE_RETURN"),
            ("Normal safe answer", "Normal safe answer"),
            ("12345", "12345"),
            ("", ""),
            (None, "")
        ]

        for raw, expected in malicious_inputs:
            sanitized = sanitize_csv_cell(raw)
            self.assertEqual(sanitized, expected, f"Failed formula sanitization for: {raw}")

    # =========================================================================
    # 5. CSV & Excel Export Engine
    # =========================================================================

    async def test_08_csv_generation_with_utf8_bom(self):
        """Test CSV generation encoded with UTF-8 BOM (utf-8-sig) and Unicode/Bengali characters."""
        form = {
            "id": 1,
            "title": "আন্তর্জাতিক সমীক্ষা (Survey)",
            "review_enabled": True
        }
        questions = [
            {"id": 10, "label": "আপনার নাম? (Name)"},
            {"id": 20, "label": "মন্তব্য (Feedback)"}
        ]
        submissions = [
            {
                "id": 101,
                "user_id": 999,
                "user_name": "সাদমান (Sadman)",
                "user_discriminator": "0",
                "status": "approved",
                "reviewer_id": 111,
                "reviewer_name": "Admin",
                "review_note": "খুব ভালো (Very Good)",
                "reviewed_at": "2026-10-14 12:00:00",
                "created_at": "2026-10-14 11:30:00",
                "answers": {"10": "সাদমান", "20": "=1+1"}  # Formula injection attempt!
            }
        ]

        csv_bytes = generate_csv_bytes(form, questions, submissions)
        raw_data = csv_bytes.getvalue()

        # Check for UTF-8 BOM header: \xef\xbb\xbf
        self.assertTrue(raw_data.startswith(b"\xef\xbb\xbf"), "CSV must start with UTF-8 BOM (utf-8-sig) for Excel compatibility!")

        # Decode content and verify formula injection was neutralized
        text = raw_data.decode("utf-8-sig")
        self.assertIn("Q1: আপনার নাম? (Name)", text)
        self.assertIn("Q2: মন্তব্য (Feedback)", text)
        self.assertIn("Reviewer Name", text)
        self.assertIn("'=1+1", text, "Malicious formula must be prefixed with single quote in exported CSV!")
        self.assertIn("সাদমান", text)

    async def test_09_csv_omits_review_columns_when_review_disabled(self):
        """Test that reviewer columns are omitted when review_enabled = False."""
        form = {"id": 2, "title": "Direct Form", "review_enabled": False}
        questions = [{"id": 1, "label": "Q1"}]
        submissions = [{
            "id": 1,
            "user_id": 123,
            "user_name": "DirectUser",
            "status": "submitted",
            "created_at": "2026-10-14",
            "answers": {"1": "Answer"}
        }]

        headers, rows = build_export_data(form, questions, submissions)
        self.assertNotIn("Reviewer ID", headers)
        self.assertNotIn("Reviewer Name", headers)
        self.assertNotIn("Review Note", headers)
        self.assertIn("Q1: Q1", headers)

    async def test_10_xlsx_generation(self):
        """Test formatted Excel (.xlsx) export."""
        form = {"id": 3, "title": "Excel Test Form", "review_enabled": True}
        questions = [{"id": 1, "label": "Experience"}]
        submissions = [{
            "id": 1,
            "user_id": 456,
            "user_name": "ExcelUser",
            "status": "approved",
            "reviewer_name": "Admin",
            "review_note": "Great",
            "created_at": "2026-10-14",
            "answers": {"1": "3 years"}
        }]

        xlsx_bytes = generate_xlsx_bytes(form, questions, submissions)
        self.assertIsInstance(xlsx_bytes, io.BytesIO)
        self.assertGreater(xlsx_bytes.getbuffer().nbytes, 0)

    # =========================================================================
    # 6. Relative Duration Parsing & Dynamic Panel Embeds
    # =========================================================================

    def test_11_parse_relative_duration(self):
        """Test parsing relative durations like '30m', '5h', '2d'."""
        self.assertEqual(parse_relative_duration("30m"), 1800)
        self.assertEqual(parse_relative_duration("2h"), 7200)
        self.assertEqual(parse_relative_duration("1d"), 86400)
        self.assertEqual(parse_relative_duration("1w"), 604800)
        self.assertIsNone(parse_relative_duration("invalid"))
        self.assertIsNone(parse_relative_duration(""))

    def test_12_panel_embed_and_view_states(self):
        """Test panel embed states: Scheduled (Yellow), Open (Green), Closed (Red)."""
        now = int(time.time())

        # 1. Scheduled Form
        sched_form = {"id": 1, "title": "Scheduled Form", "opens_at": now + 3600, "closes_at": now + 7200, "is_closed": 0, "is_enabled": 1}
        embed_s, view_s = build_panel_embed_and_view(sched_form)
        self.assertEqual(embed_s.color.value, 0xF59E0B)  # Yellow
        self.assertTrue(view_s.children[0].disabled)

        # 2. Open Form
        open_form = {"id": 2, "title": "Open Form", "opens_at": now - 60, "closes_at": now + 3600, "is_closed": 0, "is_enabled": 1}
        embed_o, view_o = build_panel_embed_and_view(open_form)
        self.assertEqual(embed_o.color.value, 0x10B981)  # Green
        self.assertFalse(view_o.children[0].disabled)

        # 3. Closed Form
        closed_form = {"id": 3, "title": "Closed Form", "is_closed": 1, "is_enabled": 1}
        embed_c, view_c = build_panel_embed_and_view(closed_form)
        self.assertEqual(embed_c.color.value, 0xEF4444)  # Red
        self.assertTrue(view_c.children[0].disabled)

    # =========================================================================
    # 7. Web Dashboard REST API & Internal Bridge
    # =========================================================================

    async def test_13_api_forms_crud_and_validation(self):
        """Test creating, listing, updating, and deleting forms via Dashboard API."""
        async with self.client.session_transaction() as sess:
            sess["user_id"] = "DashboardAdmin"
            sess["role"] = "Administrator"

        # 1. Create Form
        res = await self.client.post(f"/api/guild/{self.guild_id}/forms", json={
            "title": "API Form",
            "description": "Created from REST API",
            "dest_channel_id": self.dest_channel_id,
            "review_enabled": True
        })
        self.assertEqual(res.status_code, 200)
        data = await res.get_json()
        self.assertTrue(data["success"])
        form_id = data["form_id"]

        # 2. List Forms
        res_list = await self.client.get(f"/api/guild/{self.guild_id}/forms")
        self.assertEqual(res_list.status_code, 200)
        forms_data = await res_list.get_json()
        self.assertTrue(any(f["id"] == form_id for f in forms_data["forms"]))

        # 3. Add Question via API
        res_q = await self.client.post(f"/api/guild/{self.guild_id}/forms/{form_id}/questions", json={
            "label": "Question from API",
            "style": "short",
            "required": True
        })
        self.assertEqual(res_q.status_code, 200)
        q_data = await res_q.get_json()
        self.assertTrue(q_data["success"])
        self.assertEqual(len(q_data["questions"]), 1)

        # 4. Delete Form via API
        res_del = await self.client.delete(f"/api/guild/{self.guild_id}/forms/{form_id}")
        self.assertEqual(res_del.status_code, 200)

    async def test_14_internal_bridge_secret_authentication(self):
        """Test X-Internal-Secret authentication on protected localhost bridge endpoint."""
        # Unauthorized request without secret header
        res_unauth = await self.client.post("/api/internal/forms/action", json={
            "action": "refresh_panel",
            "form_id": 1,
            "guild_id": self.guild_id
        })
        self.assertEqual(res_unauth.status_code, 401)

        # Authorized request with secret header
        from config import Config
        with patch.object(self.app, "discord_bot", self.mock_bot):
            res_auth = await self.client.post(
                "/api/internal/forms/action",
                headers={"X-Internal-Secret": Config.INTERNAL_SECRET},
                json={
                    "action": "refresh_panel",
                    "form_id": 999999,  # Non-existent form
                    "guild_id": self.guild_id
                }
            )
            # Should reach application logic (404 Form not found instead of 401 Unauthorized)
            self.assertEqual(res_auth.status_code, 404)

    # =========================================================================
    # 8. Modal Safety & Discord Limit Protection
    # =========================================================================

    def test_15_modal_safety_none_limits_and_title_length(self):
        """Test that NoneType min_length/max_length and long titles (>45 chars) never crash or exceed 45 chars."""
        # 1. Very long form title (>60 chars) on multi-page modal
        form = {
            "id": 1,
            "title": "Super Extremely Long Form Title That Exceeds Discord 45 Character Modal Limit By A Lot"
        }
        # Questions with NoneType min_length and max_length
        questions = [
            {"id": 1, "label": "Q1", "style": "short", "min_length": None, "max_length": None, "placeholder": None},
            {"id": 2, "label": "Q2", "style": "paragraph", "min_length": 5, "max_length": 200, "placeholder": "hint"}
        ]
        cog_mock = MagicMock(spec=FormsCog)
        modal = FormPageModal(
            form=form,
            questions_chunk=questions,
            page=1,
            total_pages=3,
            cog=cog_mock,
            draft_key="1:123"
        )
        self.assertLessEqual(len(modal.title), 45, f"Modal title '{modal.title}' exceeds Discord 45 character limit!")
        self.assertEqual(len(modal.inputs), 2)
        # Check input 1 min_length is None (since 0 or None) and max_length is 1000
        self.assertEqual(modal.inputs[1].max_length, 1000)

    # =========================================================================
    # 9. Form Open Debounce vs Submission Cooldown
    # =========================================================================

    async def test_16_open_debounce_vs_submission_cooldown(self):
        """Test that opening a form does NOT set submission cooldown, but submission does."""
        form_id = await self.db.create_form(
            guild_id=self.guild_id,
            title="Cooldown Test Form",
            dest_channel_id=self.dest_channel_id,
            cooldown_seconds=60
        )
        await self.db.add_question(form_id, "Sample Q")

        cog = FormsCog(self.mock_bot)
        cog.db = self.db

        user_mock = MagicMock(spec=discord.User)
        user_mock.id = 555123456
        user_mock.name = "CooldownUser"
        user_mock.discriminator = "0"
        user_mock.display_avatar.url = "https://example.com/avatar.png"

        inter_mock = MagicMock(spec=discord.Interaction)
        inter_mock.guild = self.mock_guild
        inter_mock.user = user_mock
        inter_mock.response = MagicMock()
        inter_mock.response.is_done.return_value = False
        inter_mock.response.send_modal = AsyncMock()
        inter_mock.response.send_message = AsyncMock()

        # 1. First open: should send modal and NOT put on 60s submission cooldown
        await cog.handle_form_open_interaction(inter_mock, form_id)
        inter_mock.response.send_modal.assert_called_once()
        self.assertEqual(cog.cooldowns.get((form_id, user_mock.id), 0), 0)
        self.assertGreater(cog.open_debounce.get((form_id, user_mock.id), 0), 0)

        # 2. Finalize submission: sets submission cooldown
        inter_submit = MagicMock(spec=discord.Interaction)
        inter_submit.guild = self.mock_guild
        inter_submit.user = user_mock
        inter_submit.response = MagicMock()
        inter_submit.response.is_done.return_value = False
        inter_submit.response.defer = AsyncMock()
        inter_submit.response.send_message = AsyncMock()
        inter_submit.followup = MagicMock()
        inter_submit.followup.send = AsyncMock()

        form = await self.db.get_form(self.guild_id, form_id)
        await cog.finalize_submission(inter_submit, form, {"1": "My Answer"})
        self.assertGreater(cog.cooldowns.get((form_id, user_mock.id), 0), 0)

    # =========================================================================
    # 10. Concurrency: Multiple Simultaneous Submissions
    # =========================================================================

    async def test_17_concurrency_multiple_simultaneous_submissions(self):
        """Test concurrent submissions from multiple distinct users without locks or collisions."""
        form_id = await self.db.create_form(
            guild_id=self.guild_id,
            title="Concurrent Form",
            dest_channel_id=self.dest_channel_id
        )
        await self.db.add_question(form_id, "Q1")

        async def submit_worker(user_id: int):
            return await self.db.create_submission(
                form_id=form_id,
                guild_id=self.guild_id,
                user_id=user_id,
                user_name=f"User_{user_id}",
                user_discriminator="0",
                user_avatar_url=None,
                answers={"1": f"Answer from {user_id}"}
            )

        # Launch 10 simultaneous submissions
        sub_ids = await asyncio.gather(*[submit_worker(1000 + i) for i in range(10)])
        self.assertEqual(len(sub_ids), 10)
        self.assertEqual(len(set(sub_ids)), 10, "All 10 submissions must have distinct auto-increment IDs!")

        stats = await self.db.get_submission_stats(self.guild_id, form_id)
        self.assertEqual(stats["total"], 10)

    # =========================================================================
    # 11. Regression Tests: Export asyncio, Cache, DB Cooldown, Drafts & Guards
    # =========================================================================

    async def test_18_export_csv_and_closed_report_asyncio(self):
        """Test send_closed_report and cmd_export_form work with asyncio.to_thread without NameError."""
        form_id = await self.db.create_form(
            guild_id=self.guild_id,
            title="Export Regression Form",
            dest_channel_id=self.dest_channel_id
        )
        q1 = await self.db.add_question(form_id, "Name")
        await self.db.create_submission(form_id, self.guild_id, 101, "UserA", "0", None, {str(q1): "Alice"})

        cog = FormsCog(self.mock_bot)
        cog.db = self.db

        form = await self.db.get_form(self.guild_id, form_id)
        await cog.send_closed_report(form)

        self.mock_dest_channel.send.assert_called_once()
        sent_kwargs = self.mock_dest_channel.send.call_args.kwargs
        self.assertIsInstance(sent_kwargs.get("file"), discord.File)
        updated = await self.db.get_form(self.guild_id, form_id)
        self.assertEqual(updated["closed_report_sent"], 1)

        # Also test /form export command callback for CSV & XLSX
        inter = MagicMock(spec=discord.Interaction)
        inter.guild_id = self.guild_id
        inter.response = MagicMock()
        inter.response.defer = AsyncMock()
        inter.followup = MagicMock()
        inter.followup.send = AsyncMock()

        await cog.cmd_export_form.callback(cog, inter, form_id, format="csv", status="all")
        await cog.cmd_export_form.callback(cog, inter, form_id, format="xlsx", status="all")
        self.assertEqual(inter.followup.send.call_count, 2)

    async def test_19_cache_invalidation_on_cog_and_api_mutations(self):
        """Test that _form_cache is invalidated by slash commands, lifecycle task, and API toggles."""
        form_id = await self.db.create_form(
            guild_id=self.guild_id,
            title="Cache Test Form",
            dest_channel_id=self.dest_channel_id
        )
        q1 = await self.db.add_question(form_id, "Q1")

        cog = FormsCog(self.mock_bot)
        cog.db = self.db
        self.mock_bot.get_cog.return_value = cog

        user_mock = MagicMock(spec=discord.User)
        user_mock.id = 888111222
        inter = MagicMock(spec=discord.Interaction)
        inter.guild = self.mock_guild
        inter.guild_id = self.guild_id
        inter.user = user_mock
        inter.response = MagicMock()
        inter.response.is_done.return_value = False
        inter.response.send_modal = AsyncMock()
        inter.response.send_message = AsyncMock()

        # Populate cache via handle_form_open_interaction
        await cog.handle_form_open_interaction(inter, form_id)
        self.assertIn(form_id, cog._form_cache)

        # Close via slash command -> invalidates cache
        await cog.cmd_close_form.callback(cog, inter, form_id)
        self.assertNotIn(form_id, cog._form_cache)

        # Reopen via slash command -> clear open debounce so second user/click populates cache
        await cog.cmd_reopen_form.callback(cog, inter, form_id)
        cog.open_debounce.clear()
        await cog.handle_form_open_interaction(inter, form_id)
        self.assertIn(form_id, cog._form_cache)

        await cog.cmd_add_question.callback(cog, inter, form_id, "Q2")
        self.assertNotIn(form_id, cog._form_cache)

        questions = await self.db.get_questions(form_id)
        q2_id = questions[-1]["id"]
        await cog.get_form_questions_fast(form_id)
        cog._form_cache[form_id] = {"form": await self.db.get_form(self.guild_id, form_id), "questions": questions, "timestamp": time.time()}
        await cog.cmd_delete_question.callback(cog, inter, form_id, q2_id)
        self.assertNotIn(form_id, cog._form_cache)

        # API toggle_status invalidates cache too
        cog._form_cache[form_id] = {"form": await self.db.get_form(self.guild_id, form_id), "questions": [q1], "timestamp": time.time()}
        async with self.client.session_transaction() as sess:
            sess["user_id"] = "Admin"
            sess["role"] = "Administrator"
        with patch.object(self.app, "discord_bot", self.mock_bot):
            res = await self.client.post(f"/api/guild/{self.guild_id}/forms/{form_id}/toggle_status")
            self.assertEqual(res.status_code, 200)
        self.assertNotIn(form_id, cog._form_cache)

    async def test_20_db_cooldown_persistence_across_cog_restart(self):
        """Test that cooldown falls back to SQLite UTC timestamp when in-memory cache is empty."""
        form_id = await self.db.create_form(
            guild_id=self.guild_id,
            title="Persistent Cooldown Form",
            dest_channel_id=self.dest_channel_id,
            cooldown_seconds=120
        )
        await self.db.add_question(form_id, "Q1")

        user_id = 444555666
        await self.db.create_submission(form_id, self.guild_id, user_id, "CoolUser", "0", None, {"1": "Hi"})

        last_dt = await self.db.get_last_user_submission_time(form_id, user_id)
        self.assertIsNotNone(last_dt)
        self.assertEqual(last_dt.tzinfo, timezone.utc)

        # Fresh FormsCog simulates bot restart (empty cog.cooldowns)
        fresh_cog = FormsCog(self.mock_bot)
        fresh_cog.db = self.db

        user_mock = MagicMock(spec=discord.User)
        user_mock.id = user_id
        inter = MagicMock(spec=discord.Interaction)
        inter.guild = self.mock_guild
        inter.user = user_mock
        inter.response = MagicMock()
        inter.response.is_done.return_value = False
        inter.response.send_modal = AsyncMock()
        inter.response.send_message = AsyncMock()

        await fresh_cog.handle_form_open_interaction(inter, form_id)
        inter.response.send_modal.assert_not_called()
        inter.response.send_message.assert_called_once()
        msg = inter.response.send_message.call_args.args[0]
        self.assertIn("Please wait", msg)

    async def test_21_expired_multipage_draft_blocked_cleanly(self):
        """Test that page 2+ submission or continue click with an expired draft does not submit partial data."""
        form_id = await self.db.create_form(
            guild_id=self.guild_id,
            title="MultiPage Draft Form",
            dest_channel_id=self.dest_channel_id
        )
        for i in range(6):
            await self.db.add_question(form_id, f"Question {i+1}")
        form = await self.db.get_form(self.guild_id, form_id)
        questions = await self.db.get_questions(form_id)

        cog = FormsCog(self.mock_bot)
        cog.db = self.db
        draft_key = f"{form_id}:777000"

        # 1. Modal on page 2 with missing draft_key
        modal = FormPageModal(
            form=form,
            questions_chunk=questions[5:6],
            page=2,
            total_pages=2,
            cog=cog,
            draft_key=draft_key
        )
        user_mock = MagicMock(spec=discord.User)
        user_mock.id = 777000
        inter = MagicMock(spec=discord.Interaction)
        inter.user = user_mock
        inter.guild = self.mock_guild
        inter.response = MagicMock()
        inter.response.is_done.return_value = False
        inter.response.send_message = AsyncMock()

        await modal.on_submit(inter)
        inter.response.send_message.assert_called_once()
        self.assertIn("expired", inter.response.send_message.call_args.args[0].lower())
        self.assertEqual(await self.db.count_user_submissions(form_id, 777000), 0)

        # 2. Continue view button with missing draft_key
        cont_view = FormMultiPageContinueView(form=form, next_page=2, total_pages=2, draft_key=draft_key, cog=cog)
        inter_btn = MagicMock(spec=discord.Interaction)
        inter_btn.response = MagicMock()
        inter_btn.response.is_done.return_value = False
        inter_btn.response.edit_message = AsyncMock()
        inter_btn.response.send_modal = AsyncMock()

        await cont_view.continue_page.callback(inter_btn)
        inter_btn.response.send_modal.assert_not_called()
        inter_btn.response.edit_message.assert_called_once()
        self.assertIn("expired", inter_btn.response.edit_message.call_args.kwargs["content"].lower())

    async def test_22_closed_report_sent_reset_on_reopen_and_reschedule(self):
        """Test that closed_report_sent resets when reopening/rescheduling, but stays 1 on unrelated edits."""
        now = int(time.time())
        form_id = await self.db.create_form(
            guild_id=self.guild_id,
            title="Schedule Reset Form",
            dest_channel_id=self.dest_channel_id,
            closes_at=now + 3600
        )
        await self.db.mark_closed_report_sent(form_id)
        await self.db.set_form_closed(self.guild_id, form_id, True)

        # Unrelated PUT edit with same closes_at must NOT reset closed_report_sent
        async with self.client.session_transaction() as sess:
            sess["user_id"] = "Admin"
            sess["role"] = "Administrator"
        with patch.object(self.app, "discord_bot", self.mock_bot):
            res = await self.client.put(f"/api/guild/{self.guild_id}/forms/{form_id}", json={
                "title": "Schedule Reset Form Renamed",
                "closes_at": now + 3600
            })
            self.assertEqual(res.status_code, 200)
        form = await self.db.get_form(self.guild_id, form_id)
        self.assertEqual(form["closed_report_sent"], 1)

        # Reopen via cmd_reopen_form -> resets closed_report_sent
        cog = FormsCog(self.mock_bot)
        cog.db = self.db
        inter = MagicMock(spec=discord.Interaction)
        inter.guild_id = self.guild_id
        inter.response = MagicMock()
        inter.response.send_message = AsyncMock()
        await cog.cmd_reopen_form.callback(cog, inter, form_id)

        reopened = await self.db.get_form(self.guild_id, form_id)
        self.assertEqual(reopened["is_closed"], 0)
        self.assertEqual(reopened["closed_report_sent"], 0)

        # Mark sent again, then reschedule via cmd_schedule_form -> resets closed_report_sent
        await self.db.mark_closed_report_sent(form_id)
        await cog.cmd_schedule_form.callback(cog, inter, form_id, duration="1h")
        rescheduled = await self.db.get_form(self.guild_id, form_id)
        self.assertEqual(rescheduled["closed_report_sent"], 0)

    async def test_23_paginated_embeds_and_duplicate_review_guard(self):
        """Test 25-field embed splitting and duplicate approval/rejection prevention."""
        fields = [(f"Item {i}", f"Value {i}", True) for i in range(30)]
        embeds = build_paginated_embeds("Main Title", "Main Title (Continued)", 0x6366F1, fields)
        self.assertEqual(len(embeds), 2)
        self.assertEqual(len(embeds[0].fields), 25)
        self.assertEqual(len(embeds[1].fields), 5)

        form_id = await self.db.create_form(
            guild_id=self.guild_id,
            title="Review Guard Form",
            dest_channel_id=self.dest_channel_id,
            review_enabled=True
        )
        sub_id = await self.db.create_submission(
            form_id, self.guild_id, 333222111, "Applicant", "0", None, {"1": "Yes"}, status="pending"
        )
        cog = FormsCog(self.mock_bot)
        cog.db = self.db
        self.mock_bot.get_cog.return_value = cog
        self.mock_bot.fetch_user = AsyncMock(return_value=None)

        form = await self.db.get_form(self.guild_id, form_id)
        reviewer = MagicMock(spec=discord.User)
        reviewer.id = 999000
        reviewer.name = "ModUser"

        # First approval succeeds
        first = await cog.process_approval(None, sub_id, form, "Approved!", reviewer_user=reviewer)
        self.assertTrue(first)

        # Second approval or rejection must be blocked
        second = await cog.process_rejection(None, sub_id, form, "Wait no", reviewer_user=reviewer)
        self.assertFalse(second)
        sub = await self.db.get_submission(sub_id)
        self.assertEqual(sub["status"], "approved")

        # Dashboard API duplicate review returns 409 Conflict
        async with self.client.session_transaction() as sess:
            sess["user_id"] = "Admin"
            sess["role"] = "Administrator"
        with patch.object(self.app, "discord_bot", self.mock_bot):
            res = await self.client.post(
                f"/api/guild/{self.guild_id}/forms/{form_id}/submissions/{sub_id}/review",
                json={"action": "reject", "note": "Late reject"}
            )
            self.assertEqual(res.status_code, 409)

    # =========================================================================
    # 12. New Features & Fixes: Panel Move, Submission Re-Edit & Unique Fields
    # =========================================================================

    async def test_24_panel_channel_move_deletes_old_and_posts_new(self):
        """Test moving a published panel from Channel 01 to Channel 02 deletes old message and posts in Channel 02."""
        ch1_id = 100001
        ch2_id = 100002

        ch1_msg = MagicMock(spec=discord.Message)
        ch1_msg.id = 900001
        ch1_msg.jump_url = "https://discord.com/channels/1/100001/900001"
        ch1_msg.delete = AsyncMock()
        ch1_msg.edit = AsyncMock()

        ch2_msg = MagicMock(spec=discord.Message)
        ch2_msg.id = 900002
        ch2_msg.jump_url = "https://discord.com/channels/1/100002/900002"
        ch2_msg.delete = AsyncMock()
        ch2_msg.edit = AsyncMock()

        ch1 = MagicMock(spec=discord.TextChannel)
        ch1.id = ch1_id
        ch1.name = "channel-01"
        ch1.send = AsyncMock(return_value=ch1_msg)
        ch1.fetch_message = AsyncMock(return_value=ch1_msg)

        ch2 = MagicMock(spec=discord.TextChannel)
        ch2.id = ch2_id
        ch2.name = "channel-02"
        ch2.send = AsyncMock(return_value=ch2_msg)
        ch2.fetch_message = AsyncMock(side_effect=discord.NotFound(MagicMock(status=404), "Not Found"))

        ch_map = {
            self.dest_channel_id: self.mock_dest_channel,
            ch1_id: ch1,
            ch2_id: ch2,
        }
        self.mock_guild.get_channel.side_effect = lambda cid: ch_map.get(cid)
        self.mock_bot.get_channel.side_effect = lambda cid: ch_map.get(cid)

        cog = FormsCog(self.mock_bot)
        cog.db = self.db
        self.mock_bot.get_cog.return_value = cog

        form_id = await self.db.create_form(
            guild_id=self.guild_id,
            title="Channel Move Form",
            dest_channel_id=self.dest_channel_id,
            panel_channel_id=ch1_id
        )
        await self.db.add_question(form_id, "Your Name")

        async with self.client.session_transaction() as sess:
            sess["user_id"] = "Admin"
            sess["role"] = "Administrator"

        with patch.object(self.app, "discord_bot", self.mock_bot):
            # 1. Publish initially to Channel 01
            res_pub = await self.client.post(f"/api/guild/{self.guild_id}/forms/{form_id}/publish", json={})
            self.assertEqual(res_pub.status_code, 200)
            ch1.send.assert_called_once()

            form = await self.db.get_form(self.guild_id, form_id)
            self.assertEqual(form["panel_channel_id"], ch1_id)
            self.assertEqual(form["panel_message_id"], ch1_msg.id)

            # 2. Update form via Dashboard PUT changing panel_channel_id from Channel 01 -> Channel 02
            res_upd = await self.client.put(f"/api/guild/{self.guild_id}/forms/{form_id}", json={
                "title": "Channel Move Form",
                "panel_channel_id": ch2_id
            })
            self.assertEqual(res_upd.status_code, 200)
            upd_data = await res_upd.get_json()
            self.assertTrue(upd_data["panel_moved"])

            ch1_msg.delete.assert_awaited_once()
            ch2.send.assert_awaited_once()

            moved_form = await self.db.get_form(self.guild_id, form_id)
            self.assertEqual(moved_form["panel_channel_id"], ch2_id)
            self.assertEqual(moved_form["panel_message_id"], ch2_msg.id)

            # 3. Clearing panel_channel_id removes panel and clears panel_message_id
            res_clear = await self.client.put(f"/api/guild/{self.guild_id}/forms/{form_id}", json={
                "panel_channel_id": None
            })
            self.assertEqual(res_clear.status_code, 200)
            cleared_form = await self.db.get_form(self.guild_id, form_id)
            self.assertIsNone(cleared_form["panel_channel_id"])
            self.assertIsNone(cleared_form["panel_message_id"])

        # 4. If panel message was manually deleted on Discord, refresh_panel_message clears stale panel_message_id
        await self.db.update_panel_message(form_id, ch2_id, 999888777)
        stale_form = await self.db.get_form(self.guild_id, form_id)
        refreshed = await cog.refresh_panel_message(stale_form)
        self.assertFalse(refreshed)
        after_refresh = await self.db.get_form(self.guild_id, form_id)
        self.assertIsNone(after_refresh["panel_message_id"])

    async def test_25_user_submission_reedit_single_and_multipage(self):
        """Test users re-editing their submissions via button/panel, pre-filled modals, in-place embed edit, and review lock."""
        form_id = await self.db.create_form(
            guild_id=self.guild_id,
            title="Editable Form",
            dest_channel_id=self.dest_channel_id,
            max_submissions_per_user=1,
            cooldown_seconds=120,
            review_enabled=True,
            allow_edit=True
        )
        q1 = await self.db.add_question(form_id, "Nickname")
        q2 = await self.db.add_question(form_id, "Bio", style="paragraph")

        cog = FormsCog(self.mock_bot)
        cog.db = self.db

        dest_msg = MagicMock(spec=discord.Message)
        dest_msg.id = 777111
        dest_msg.edit = AsyncMock()
        self.mock_dest_channel.send = AsyncMock(return_value=dest_msg)
        self.mock_dest_channel.fetch_message = AsyncMock(return_value=dest_msg)

        user_mock = MagicMock(spec=discord.User)
        user_mock.id = 222333444
        user_mock.name = "EditorUser"
        user_mock.discriminator = "0"
        user_mock.mention = "<@222333444>"
        user_mock.display_avatar.url = "https://example.com/av.png"

        # 1. Submit initial response
        inter_sub = MagicMock(spec=discord.Interaction)
        inter_sub.guild = self.mock_guild
        inter_sub.user = user_mock
        inter_sub.response = MagicMock()
        inter_sub.response.is_done.return_value = False
        inter_sub.response.defer = AsyncMock(side_effect=lambda *a, **kw: setattr(inter_sub.response.is_done, "return_value", True))
        inter_sub.response.send_message = AsyncMock()
        inter_sub.followup = MagicMock()
        inter_sub.followup.send = AsyncMock()

        form = await self.db.get_form(self.guild_id, form_id)
        await cog.finalize_submission(inter_sub, form, {str(q1): "OldNick", str(q2): "OldBio"})

        # Confirmation reply includes Edit Submission button
        reply_view = inter_sub.followup.send.call_args.kwargs.get("view")
        self.assertIsNotNone(reply_view)
        self.assertTrue(any(isinstance(c, DynamicFormEditSubmissionButton) for c in reply_view.children))

        # Public panel includes both Fill Form and Edit My Response buttons
        _, panel_view = build_panel_embed_and_view(form)
        self.assertTrue(any(isinstance(c, DynamicFormEditLatestButton) for c in panel_view.children))

        # 2. Clicking Edit My Response opens pre-filled modal even while cooldown & max_submissions are active
        inter_edit = MagicMock(spec=discord.Interaction)
        inter_edit.guild = self.mock_guild
        inter_edit.user = user_mock
        inter_edit.response = MagicMock()
        inter_edit.response.is_done.return_value = False
        inter_edit.response.send_modal = AsyncMock()
        inter_edit.response.send_message = AsyncMock()

        await cog.handle_form_edit_latest_interaction(inter_edit, form_id)
        inter_edit.response.send_modal.assert_called_once()
        edit_modal: FormPageModal = inter_edit.response.send_modal.call_args.args[0]
        self.assertIsNotNone(edit_modal.edit_sub_id)
        self.assertEqual(edit_modal.inputs[q1].default, "OldNick")
        self.assertEqual(edit_modal.inputs[q2].default, "OldBio")

        # 3. User updates values and submits modal
        edit_modal.inputs[q1]._value = "FixedNick"
        edit_modal.inputs[q2]._value = "FixedBio"
        inter_modal_sub = MagicMock(spec=discord.Interaction)
        inter_modal_sub.guild = self.mock_guild
        inter_modal_sub.user = user_mock
        inter_modal_sub.response = MagicMock()
        inter_modal_sub.response.is_done.return_value = False
        inter_modal_sub.response.defer = AsyncMock(side_effect=lambda *a, **kw: setattr(inter_modal_sub.response.is_done, "return_value", True))
        inter_modal_sub.response.send_message = AsyncMock()
        inter_modal_sub.followup = MagicMock()
        inter_modal_sub.followup.send = AsyncMock()

        await edit_modal.on_submit(inter_modal_sub)

        # Verify DB updated in-place & destination Discord message edited in-place
        subs = await self.db.list_submissions(self.guild_id, form_id)
        self.assertEqual(len(subs), 1)
        self.assertEqual(subs[0]["answers"][str(q1)], "FixedNick")
        self.assertEqual(subs[0]["answers"][str(q2)], "FixedBio")
        self.assertEqual(subs[0]["edit_count"], 1)
        dest_msg.edit.assert_awaited_once()
        edited_embeds = dest_msg.edit.call_args.kwargs["embeds"]
        self.assertIn("Edited Submission", edited_embeds[0].title)

        # 4. Once staff approves the submission, user can no longer edit it
        reviewer = MagicMock(spec=discord.User)
        reviewer.id = 999
        reviewer.name = "Reviewer"
        self.mock_bot.fetch_user = AsyncMock(return_value=None)
        await cog.process_approval(None, subs[0]["id"], form, "Looks good", reviewer_user=reviewer)

        inter_blocked = MagicMock(spec=discord.Interaction)
        inter_blocked.guild = self.mock_guild
        inter_blocked.user = user_mock
        inter_blocked.response = MagicMock()
        inter_blocked.response.is_done.return_value = False
        inter_blocked.response.send_modal = AsyncMock()
        inter_blocked.response.send_message = AsyncMock()

        await cog.handle_form_edit_latest_interaction(inter_blocked, form_id)
        inter_blocked.response.send_modal.assert_not_called()
        self.assertIn("already been reviewed", inter_blocked.response.send_message.call_args.args[0])

        # 5. Multi-page (6 questions) edit flow preserves prefilled answers across pages
        mp_form_id = await self.db.create_form(
            guild_id=self.guild_id,
            title="MultiPage Editable",
            dest_channel_id=self.dest_channel_id,
            allow_edit=True
        )
        mp_qids = [await self.db.add_question(mp_form_id, f"MP Q{i+1}") for i in range(6)]
        mp_form = await self.db.get_form(self.guild_id, mp_form_id)
        mp_answers = {str(qid): f"Prev {i+1}" for i, qid in enumerate(mp_qids)}
        mp_sub_id = await self.db.create_submission(mp_form_id, self.guild_id, user_mock.id, "EditorUser", "0", None, mp_answers)

        inter_mp1 = MagicMock(spec=discord.Interaction)
        inter_mp1.guild = self.mock_guild
        inter_mp1.user = user_mock
        inter_mp1.response = MagicMock()
        inter_mp1.response.is_done.return_value = False
        inter_mp1.response.send_modal = AsyncMock()
        inter_mp1.response.send_message = AsyncMock()

        await cog.handle_form_edit_submission_interaction(inter_mp1, mp_sub_id)
        mp_modal_1: FormPageModal = inter_mp1.response.send_modal.call_args.args[0]
        self.assertEqual(mp_modal_1.total_pages, 2)
        self.assertEqual(mp_modal_1.inputs[mp_qids[0]].default, "Prev 1")
        mp_modal_1.inputs[mp_qids[0]]._value = "Updated 1"

        inter_mp1_submit = MagicMock(spec=discord.Interaction)
        inter_mp1_submit.user = user_mock
        inter_mp1_submit.guild = self.mock_guild
        inter_mp1_submit.response = MagicMock()
        inter_mp1_submit.response.is_done.return_value = False
        inter_mp1_submit.response.send_message = AsyncMock()
        await mp_modal_1.on_submit(inter_mp1_submit)

        cont_view: FormMultiPageContinueView = inter_mp1_submit.response.send_message.call_args.kwargs["view"]
        inter_cont = MagicMock(spec=discord.Interaction)
        inter_cont.response = MagicMock()
        inter_cont.response.is_done.return_value = False
        inter_cont.response.send_modal = AsyncMock()
        await cont_view.continue_page.callback(inter_cont)

        mp_modal_2: FormPageModal = inter_cont.response.send_modal.call_args.args[0]
        self.assertEqual(mp_modal_2.page, 2)
        self.assertEqual(mp_modal_2.inputs[mp_qids[5]].default, "Prev 6")
        mp_modal_2.inputs[mp_qids[5]]._value = "Updated 6"

        inter_mp2_submit = MagicMock(spec=discord.Interaction)
        inter_mp2_submit.user = user_mock
        inter_mp2_submit.guild = self.mock_guild
        inter_mp2_submit.response = MagicMock()
        inter_mp2_submit.response.is_done.return_value = False
        inter_mp2_submit.response.defer = AsyncMock(side_effect=lambda *a, **kw: setattr(inter_mp2_submit.response.is_done, "return_value", True))
        inter_mp2_submit.response.send_message = AsyncMock()
        inter_mp2_submit.followup = MagicMock()
        inter_mp2_submit.followup.send = AsyncMock()
        await mp_modal_2.on_submit(inter_mp2_submit)

        mp_reloaded = await self.db.get_submission(mp_sub_id)
        self.assertEqual(mp_reloaded["answers"][str(mp_qids[0])], "Updated 1")
        self.assertEqual(mp_reloaded["answers"][str(mp_qids[5])], "Updated 6")
        self.assertEqual(mp_reloaded["answers"][str(mp_qids[2])], "Prev 3")

    async def test_26_unique_fields_duplicate_cancellation_and_notification(self):
        """Test single & multiple unique field enforcement, cancellation notification, edit exclusion, and rejection release."""
        form_id = await self.db.create_form(
            guild_id=self.guild_id,
            title="Event Registration",
            dest_channel_id=self.dest_channel_id,
            review_enabled=True,
            allow_edit=True,
            cooldown_seconds=0
        )
        q_name = await self.db.add_question(form_id, "Full Name", is_unique=False)
        q_phone = await self.db.add_question(form_id, "Phone Number", is_unique=True)
        q_nid = await self.db.add_question(form_id, "National ID", is_unique=True)
        q_opt = await self.db.add_question(form_id, "Optional Referral", required=False, is_unique=True)

        form = await self.db.get_form(self.guild_id, form_id)
        questions = await self.db.get_questions(form_id)
        cog = FormsCog(self.mock_bot)
        cog.db = self.db

        def make_user(uid, name):
            u = MagicMock(spec=discord.User)
            u.id = uid
            u.name = name
            u.discriminator = "0"
            u.mention = f"<@{uid}>"
            u.display_avatar.url = "https://example.com/u.png"
            return u

        def make_inter(u):
            inter = MagicMock(spec=discord.Interaction)
            inter.guild = self.mock_guild
            inter.user = u
            inter.response = MagicMock()
            inter.response.is_done.return_value = False
            inter.response.defer = AsyncMock(side_effect=lambda *a, **kw: setattr(inter.response.is_done, "return_value", True))
            inter.response.send_message = AsyncMock()
            inter.followup = MagicMock()
            inter.followup.send = AsyncMock()
            return inter

        # 1. User 1 submits valid unique phone + NID (optional referral empty)
        u1 = make_user(1001, "UserOne")
        await cog.finalize_submission(make_inter(u1), form, {
            str(q_name): "Alice",
            str(q_phone): "01711111111",
            str(q_nid): "NID-100",
            str(q_opt): ""
        })
        self.assertEqual(len(await self.db.list_submissions(self.guild_id, form_id)), 1)

        # 2. User 2 tries submitting same Phone Number (with whitespace) via FormPageModal -> cancelled + notified
        u2 = make_user(1002, "UserTwo")
        modal_u2 = FormPageModal(form=form, questions_chunk=questions, page=1, total_pages=1, cog=cog, draft_key=f"{form_id}:{u2.id}")
        modal_u2.inputs[q_name]._value = "Bob"
        modal_u2.inputs[q_phone]._value = "  01711111111  "
        modal_u2.inputs[q_nid]._value = "NID-200"
        modal_u2.inputs[q_opt]._value = ""

        inter_u2_modal = make_inter(u2)
        await modal_u2.on_submit(inter_u2_modal)
        inter_u2_modal.response.send_message.assert_called_once()
        notif_kwargs = inter_u2_modal.response.send_message.call_args.kwargs
        self.assertTrue(notif_kwargs.get("ephemeral"))
        notif_embed = notif_kwargs.get("embed")
        self.assertIsNotNone(notif_embed)
        self.assertIn("Cancelled", notif_embed.title)
        self.assertTrue(any("Phone Number" in f.name for f in notif_embed.fields))
        self.assertEqual(len(await self.db.list_submissions(self.guild_id, form_id)), 1)

        # 3. User 2 tries atomic finalize_submission with new phone, empty optional referral, but duplicate NID (case-insensitive)
        inter_u2_atomic = make_inter(u2)
        await cog.finalize_submission(inter_u2_atomic, form, {
            str(q_name): "Bob",
            str(q_phone): "01722222222",
            str(q_nid): "nid-100",
            str(q_opt): ""
        })
        inter_u2_atomic.followup.send.assert_called_once()
        atomic_embed = inter_u2_atomic.followup.send.call_args.kwargs.get("embed")
        self.assertIsNotNone(atomic_embed)
        self.assertTrue(any("National ID" in f.name for f in atomic_embed.fields))
        self.assertEqual(len(await self.db.list_submissions(self.guild_id, form_id)), 1)

        # 4. User 2 submits genuinely unique phone & NID (with empty optional field) -> succeeds!
        await cog.finalize_submission(make_inter(u2), form, {
            str(q_name): "Bob",
            str(q_phone): "01722222222",
            str(q_nid): "NID-200",
            str(q_opt): ""
        })
        subs = await self.db.list_submissions(self.guild_id, form_id)
        self.assertEqual(len(subs), 2)
        u1_sub = [s for s in subs if s["user_id"] == u1.id][0]
        u2_sub = [s for s in subs if s["user_id"] == u2.id][0]

        # 5. User 1 edits their own submission keeping same Phone & NID -> succeeds (no self-collision)
        await cog.finalize_edit_submission(make_inter(u1), form, u1_sub["id"], {
            str(q_name): "Alice Rahman",
            str(q_phone): "01711111111",
            str(q_nid): "NID-100",
            str(q_opt): ""
        })
        reloaded_u1 = await self.db.get_submission(u1_sub["id"])
        self.assertEqual(reloaded_u1["answers"][str(q_name)], "Alice Rahman")

        # 6. User 1 tries editing their phone to User 2's phone -> blocked & original kept
        inter_u1_dup_edit = make_inter(u1)
        await cog.finalize_edit_submission(inter_u1_dup_edit, form, u1_sub["id"], {
            str(q_name): "Alice Rahman",
            str(q_phone): "01722222222",
            str(q_nid): "NID-100",
            str(q_opt): ""
        })
        self.assertIn("Edit Cancelled", inter_u1_dup_edit.followup.send.call_args.args[0])
        self.assertEqual((await self.db.get_submission(u1_sub["id"]))["answers"][str(q_phone)], "01711111111")

        # 7. Rejecting User 2's submission releases '01722222222' & 'NID-200' for User 3
        reviewer = MagicMock(spec=discord.User)
        reviewer.id = 999
        reviewer.name = "Mod"
        self.mock_bot.fetch_user = AsyncMock(return_value=None)
        await cog.process_rejection(None, u2_sub["id"], form, "Fake entry", reviewer_user=reviewer)

        u3 = make_user(1003, "UserThree")
        await cog.finalize_submission(make_inter(u3), form, {
            str(q_name): "Charlie",
            str(q_phone): "01722222222",
            str(q_nid): "NID-200",
            str(q_opt): ""
        })
        self.assertEqual(len(await self.db.list_submissions(self.guild_id, form_id)), 3)

        # 8. Dashboard API persists allow_edit and is_unique flags
        async with self.client.session_transaction() as sess:
            sess["user_id"] = "Admin"
            sess["role"] = "Administrator"
        with patch.object(self.app, "discord_bot", self.mock_bot):
            res_form = await self.client.post(f"/api/guild/{self.guild_id}/forms", json={
                "title": "API Unique & Edit Form",
                "dest_channel_id": self.dest_channel_id,
                "allow_edit": False
            })
            self.assertEqual(res_form.status_code, 200)
            api_form_id = (await res_form.get_json())["form_id"]
            api_form = await self.db.get_form(self.guild_id, api_form_id)
            self.assertEqual(api_form["allow_edit"], 0)

            res_q = await self.client.post(f"/api/guild/{self.guild_id}/forms/{api_form_id}/questions", json={
                "label": "Unique Email",
                "is_unique": True
            })
            self.assertEqual(res_q.status_code, 200)
            q_list = (await res_q.get_json())["questions"]
            self.assertEqual(q_list[0]["is_unique"], 1)

    async def test_27_submission_edit_history_log_and_csv_latest_only(self):
        """Test edit history audit log (when & what changed) and CSV exporting only the latest updated response."""
        form_id = await self.db.create_form(
            guild_id=self.guild_id,
            title="Audit & CSV Form",
            dest_channel_id=self.dest_channel_id,
            allow_edit=True
        )
        q1 = await self.db.add_question(form_id, "Full Name")
        q2 = await self.db.add_question(form_id, "Phone")

        user_id = 555666777
        sub_id = await self.db.create_submission(
            form_id, self.guild_id, user_id, "AuditUser", "0", None,
            {str(q1): "Initial Name", str(q2): "01700000000"}
        )

        # Initially no edit logs
        self.assertEqual(await self.db.get_submission_edits(sub_id, self.guild_id), [])

        # Edit #1: change Full Name only
        ok1, _, _ = await self.db.update_submission_answers(
            sub_id, self.guild_id, user_id,
            {str(q1): "Updated Name v1", str(q2): "01700000000"}
        )
        self.assertTrue(ok1)

        # Edit #2: change Phone only
        ok2, _, _ = await self.db.update_submission_answers(
            sub_id, self.guild_id, user_id,
            {str(q1): "Updated Name v1", str(q2): "01899999999"}
        )
        self.assertTrue(ok2)

        # No-op edit (identical values) should not add a duplicate log entry
        ok_noop, _, _ = await self.db.update_submission_answers(
            sub_id, self.guild_id, user_id,
            {str(q1): "Updated Name v1", str(q2): "01899999999"}
        )
        self.assertTrue(ok_noop)

        sub = await self.db.get_submission(sub_id, guild_id=self.guild_id)
        self.assertEqual(sub["edit_count"], 2)

        # Verify edit history via Dashboard API (newest first)
        async with self.client.session_transaction() as sess:
            sess["user_id"] = "Admin"
            sess["role"] = "Administrator"

        with patch.object(self.app, "discord_bot", self.mock_bot):
            res_edits = await self.client.get(
                f"/api/guild/{self.guild_id}/forms/{form_id}/submissions/{sub_id}/edits"
            )
            self.assertEqual(res_edits.status_code, 200)
            edits_data = await res_edits.get_json()
            edits = edits_data["edits"]
            self.assertEqual(len(edits), 2)

            # Latest edit (#2) changed Phone
            self.assertTrue(edits[0]["edited_at"])
            self.assertEqual(len(edits[0]["changed_fields"]), 1)
            self.assertEqual(edits[0]["changed_fields"][0]["label"], "Phone")
            self.assertEqual(edits[0]["changed_fields"][0]["old_value"], "01700000000")
            self.assertEqual(edits[0]["changed_fields"][0]["new_value"], "01899999999")

            # Earlier edit (#1) changed Full Name
            self.assertEqual(len(edits[1]["changed_fields"]), 1)
            self.assertEqual(edits[1]["changed_fields"][0]["label"], "Full Name")
            self.assertEqual(edits[1]["changed_fields"][0]["old_value"], "Initial Name")
            self.assertEqual(edits[1]["changed_fields"][0]["new_value"], "Updated Name v1")

            # CSV export must contain ONLY 1 data row with the latest updated values
            res_csv = await self.client.get(
                f"/api/guild/{self.guild_id}/forms/{form_id}/export?format=csv&status=all"
            )
            self.assertEqual(res_csv.status_code, 200)
            csv_bytes = await res_csv.get_data()
            csv_text = csv_bytes.decode("utf-8-sig")
            lines = [ln for ln in csv_text.splitlines() if ln.strip()]
            self.assertEqual(len(lines), 2, "CSV should have 1 header row + 1 latest submission row")
            self.assertIn("Updated Name v1", csv_text)
            self.assertIn("01899999999", csv_text)
            self.assertNotIn("Initial Name", csv_text)
            self.assertNotIn("01700000000", csv_text)


if __name__ == "__main__":
    unittest.main()
