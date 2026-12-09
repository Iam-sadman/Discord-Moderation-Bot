"""
Production-Ready Forms Builder & Management Cog for Discord.py 2.x.
Features:
- Dynamic, fully controllable form questions (short & paragraph styles, limits, order)
- Discord 5-field modal limit handling: 1-5 direct modal, 6+ chained multi-page modals with in-memory draft cache
- Optional review system (Approve, Reject, DM submitter) with role hierarchy guards
- DynamicItem persistent buttons working permanently across bot and VPS restarts
- Timing, manual start/end scheduling, live countdown timestamps (<t:TIMESTAMP:R>)
- 30-second background lifecycle supervisor with auto CSV export upon expiration
- Complete slash commands suite under /form
"""

import asyncio
import io
import re
import time
import json
import logging
from typing import Optional, List, Dict, Any, Tuple
from datetime import datetime, timezone, timedelta

import discord
from discord import app_commands
from discord.ext import commands, tasks

from services.forms_db import FormsDB
from services.forms_exporter import generate_csv_bytes, generate_xlsx_bytes, OPENPYXL_AVAILABLE

logger = logging.getLogger("FormsCog")


# =============================================================================
# Helper: Parse Relative Durations (e.g., '30m', '5h', '2d')
# =============================================================================

def parse_relative_duration(duration_str: str) -> Optional[int]:
    """Parses strings like '30m', '2h', '1d', '5 days' into total seconds."""
    if not duration_str:
        return None
    s = duration_str.strip().lower()
    match = re.match(r"^(\d+)\s*(s|sec|seconds?|m|min|minutes?|h|hr|hours?|d|days?|w|weeks?)$", s)
    if not match:
        return None
    val, unit = int(match.group(1)), match.group(2)
    if unit.startswith("s"):
        return val
    elif unit.startswith("m"):
        return val * 60
    elif unit.startswith("h"):
        return val * 3600
    elif unit.startswith("d"):
        return val * 86400
    elif unit.startswith("w"):
        return val * 604800
    return None


# =============================================================================
# Dynamic Persistent Items across VPS Restarts
# =============================================================================

class DynamicFormOpenButton(discord.ui.DynamicItem[discord.ui.Button], template=r"form:open:(?P<form_id>\d+)"):
    """
    Persistent Dynamic Button for opening a form.
    Pattern: form:open:<form_id>
    """
    def __init__(
        self,
        form_id: int,
        label: str = "📝 Fill Form",
        style: discord.ButtonStyle = discord.ButtonStyle.primary,
        disabled: bool = False
    ):
        super().__init__(
            discord.ui.Button(
                label=label,
                style=style,
                disabled=disabled,
                custom_id=f"form:open:{form_id}"
            )
        )
        self.form_id = form_id

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Button, match: re.Match[str]):
        form_id = int(match.group("form_id"))
        return cls(form_id, label=item.label or "📝 Fill Form", style=item.style, disabled=item.disabled)

    @property
    def disabled(self) -> bool:
        return getattr(self.item, "disabled", False)

    @disabled.setter
    def disabled(self, value: bool) -> None:
        if hasattr(self.item, "disabled"):
            self.item.disabled = value

    @property
    def label(self) -> Optional[str]:
        return getattr(self.item, "label", None)

    @property
    def style(self) -> discord.ButtonStyle:
        return getattr(self.item, "style", discord.ButtonStyle.secondary)

    async def callback(self, interaction: discord.Interaction):
        cog: Optional[FormsCog] = interaction.client.get_cog("FormsCog")  # type: ignore
        if not cog:
            await interaction.response.send_message("❌ Forms service is currently unavailable.", ephemeral=True)
            return
        try:
            await cog.handle_form_open_interaction(interaction, self.form_id)
        except Exception as e:
            logger.exception("Error handling form open interaction for form #%s: %s", self.form_id, e)
            if not interaction.response.is_done():
                try:
                    await interaction.response.send_message("❌ An unexpected error occurred while opening the form. Please notify an administrator.", ephemeral=True)
                except Exception:
                    pass


class DynamicFormReviewButton(discord.ui.DynamicItem[discord.ui.Button], template=r"form:review:(?P<action>approve|reject|dm):(?P<sub_id>\d+)"):
    """
    Persistent Dynamic Button for reviewing a submission.
    Pattern: form:review:<action>:<sub_id>
    """
    def __init__(
        self,
        action: str,
        sub_id: int,
        label: str = "Review",
        style: discord.ButtonStyle = discord.ButtonStyle.secondary,
        emoji: Optional[str] = None,
        disabled: bool = False
    ):
        super().__init__(
            discord.ui.Button(
                label=label,
                style=style,
                emoji=emoji,
                disabled=disabled,
                custom_id=f"form:review:{action}:{sub_id}"
            )
        )
        self.action = action
        self.sub_id = sub_id

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Button, match: re.Match[str]):
        action = match.group("action")
        sub_id = int(match.group("sub_id"))
        return cls(action, sub_id, label=item.label or action.capitalize(), style=item.style, emoji=str(item.emoji) if item.emoji else None, disabled=item.disabled)

    @property
    def disabled(self) -> bool:
        return getattr(self.item, "disabled", False)

    @disabled.setter
    def disabled(self, value: bool) -> None:
        if hasattr(self.item, "disabled"):
            self.item.disabled = value

    @property
    def label(self) -> Optional[str]:
        return getattr(self.item, "label", None)

    @property
    def style(self) -> discord.ButtonStyle:
        return getattr(self.item, "style", discord.ButtonStyle.secondary)

    async def callback(self, interaction: discord.Interaction):
        cog: Optional[FormsCog] = interaction.client.get_cog("FormsCog")  # type: ignore
        if not cog:
            await interaction.response.send_message("❌ Forms service is currently unavailable.", ephemeral=True)
            return
        try:
            await cog.handle_form_review_interaction(interaction, self.action, self.sub_id)
        except Exception as e:
            logger.exception("Error handling form review interaction for sub #%s: %s", self.sub_id, e)
            if not interaction.response.is_done():
                try:
                    await interaction.response.send_message("❌ An unexpected error occurred while reviewing this submission.", ephemeral=True)
                except Exception:
                    pass


class DynamicFormEditLatestButton(discord.ui.DynamicItem[discord.ui.Button], template=r"form:edit_latest:(?P<form_id>\d+)"):
    """
    Persistent Dynamic Button allowing users to edit their latest response on a form.
    Pattern: form:edit_latest:<form_id>
    """
    def __init__(
        self,
        form_id: int,
        label: str = "✏️ Edit My Response",
        style: discord.ButtonStyle = discord.ButtonStyle.secondary,
        disabled: bool = False
    ):
        super().__init__(
            discord.ui.Button(
                label=label,
                style=style,
                disabled=disabled,
                custom_id=f"form:edit_latest:{form_id}"
            )
        )
        self.form_id = form_id

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Button, match: re.Match[str]):
        form_id = int(match.group("form_id"))
        return cls(form_id, label=item.label or "✏️ Edit My Response", style=item.style, disabled=item.disabled)

    @property
    def disabled(self) -> bool:
        return getattr(self.item, "disabled", False)

    @disabled.setter
    def disabled(self, value: bool) -> None:
        if hasattr(self.item, "disabled"):
            self.item.disabled = value

    @property
    def label(self) -> Optional[str]:
        return getattr(self.item, "label", None)

    @property
    def style(self) -> discord.ButtonStyle:
        return getattr(self.item, "style", discord.ButtonStyle.secondary)

    async def callback(self, interaction: discord.Interaction):
        cog: Optional[FormsCog] = interaction.client.get_cog("FormsCog")  # type: ignore
        if not cog:
            await interaction.response.send_message("❌ Forms service is currently unavailable.", ephemeral=True)
            return
        try:
            await cog.handle_form_edit_latest_interaction(interaction, self.form_id)
        except Exception as e:
            logger.exception("Error handling edit latest interaction for form #%s: %s", self.form_id, e)
            if not interaction.response.is_done():
                try:
                    await interaction.response.send_message("❌ An unexpected error occurred while opening your submission.", ephemeral=True)
                except Exception:
                    pass


class DynamicFormEditSubmissionButton(discord.ui.DynamicItem[discord.ui.Button], template=r"form:edit_sub:(?P<sub_id>\d+)"):
    """
    Persistent Dynamic Button for editing a specific submission ID.
    Pattern: form:edit_sub:<sub_id>
    """
    def __init__(
        self,
        sub_id: int,
        label: str = "✏️ Edit Submission",
        style: discord.ButtonStyle = discord.ButtonStyle.secondary,
        disabled: bool = False
    ):
        super().__init__(
            discord.ui.Button(
                label=label,
                style=style,
                disabled=disabled,
                custom_id=f"form:edit_sub:{sub_id}"
            )
        )
        self.sub_id = sub_id

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Button, match: re.Match[str]):
        sub_id = int(match.group("sub_id"))
        return cls(sub_id, label=item.label or "✏️ Edit Submission", style=item.style, disabled=item.disabled)

    @property
    def disabled(self) -> bool:
        return getattr(self.item, "disabled", False)

    @disabled.setter
    def disabled(self, value: bool) -> None:
        if hasattr(self.item, "disabled"):
            self.item.disabled = value

    @property
    def label(self) -> Optional[str]:
        return getattr(self.item, "label", None)

    @property
    def style(self) -> discord.ButtonStyle:
        return getattr(self.item, "style", discord.ButtonStyle.secondary)

    async def callback(self, interaction: discord.Interaction):
        cog: Optional[FormsCog] = interaction.client.get_cog("FormsCog")  # type: ignore
        if not cog:
            await interaction.response.send_message("❌ Forms service is currently unavailable.", ephemeral=True)
            return
        try:
            await cog.handle_form_edit_submission_interaction(interaction, self.sub_id)
        except Exception as e:
            logger.exception("Error handling edit submission #%s: %s", self.sub_id, e)
            if not interaction.response.is_done():
                try:
                    await interaction.response.send_message("❌ An unexpected error occurred while opening your submission.", ephemeral=True)
                except Exception:
                    pass


# =============================================================================
# Form Modals & Multi-Page View Components
# =============================================================================

class FormPageModal(discord.ui.Modal):
    """
    Dynamically generates modal fields (1 to 5) for a specific slice/page of questions.
    Supports both new submissions and pre-filled edits (edit_sub_id).
    """
    def __init__(
        self,
        form: Dict[str, Any],
        questions_chunk: List[Dict[str, Any]],
        page: int,
        total_pages: int,
        cog: "FormsCog",
        draft_key: str,
        edit_sub_id: Optional[int] = None,
        prefill_answers: Optional[Dict[str, Any]] = None,
    ):
        raw_title = str(form.get("title") or "Server Form")
        prefix = "Edit: " if edit_sub_id is not None else ""
        base_title = f"{prefix}{raw_title}"
        if total_pages > 1:
            suffix = f" (P.{page}/{total_pages})"
            max_prefix = max(10, 45 - len(suffix))
            modal_title = f"{base_title[:max_prefix]}{suffix}"
        else:
            modal_title = base_title[:45]

        super().__init__(title=modal_title[:45])
        self.form = form
        self.questions_chunk = questions_chunk
        self.page = page
        self.total_pages = total_pages
        self.cog = cog
        self.draft_key = draft_key
        self.edit_sub_id = edit_sub_id
        self.prefill_answers = prefill_answers or {}

        self.inputs: Dict[int, discord.ui.TextInput] = {}

        for q in self.questions_chunk:
            is_paragraph = str(q.get("style") or "short").lower() == "paragraph"
            text_style = discord.TextStyle.paragraph if is_paragraph else discord.TextStyle.short
            
            raw_min = q.get("min_length")
            raw_max = q.get("max_length")
            min_l = max(0, min(int(raw_min if raw_min is not None else 0), 1000))
            max_l = max(1, min(int(raw_max if raw_max is not None else 1000), 1000))
            if min_l > max_l:
                min_l = max_l

            label_text = str(q.get("label") or "Question")[:45].strip() or "Question"
            raw_ph = q.get("placeholder")
            placeholder = str(raw_ph)[:100].strip() if raw_ph else None

            prev_val = self.prefill_answers.get(str(q["id"]))
            if prev_val is None:
                prev_val = self.prefill_answers.get(q["id"])
            default_val = str(prev_val)[:max_l] if prev_val else None

            inp = discord.ui.TextInput(
                label=label_text,
                style=text_style,
                placeholder=placeholder,
                default=default_val,
                required=bool(q.get("required", True)),
                min_length=min_l if min_l > 0 else None,
                max_length=max_l
            )
            self.inputs[q["id"]] = inp
            self.add_item(inp)

    async def on_submit(self, interaction: discord.Interaction):
        try:
            # Extract answers from inputs
            chunk_answers = {}
            for qid, inp in self.inputs.items():
                chunk_answers[str(qid)] = inp.value.strip()

            # Guard against expired or reset multi-page drafts on page 2+
            if self.page > 1 and self.draft_key not in self.cog.drafts:
                await interaction.response.send_message(
                    "⌛ Your multi-page form session expired or was reset before completion. Please click **Fill Form** on the form panel to start again.",
                    ephemeral=True
                )
                return

            # Early per-page uniqueness check so user is notified immediately on duplicate fields
            conflicts = await self.cog.db.find_duplicate_unique_fields(
                self.form["id"],
                self.questions_chunk,
                chunk_answers,
                exclude_sub_id=self.edit_sub_id,
            )
            if conflicts:
                self.cog.drafts.pop(self.draft_key, None)
                notif_embed = build_duplicate_notification_embed(
                    self.form, conflicts, is_edit=self.edit_sub_id is not None
                )
                await interaction.response.send_message(
                    content="⚠️ **Submission Cancelled:** Duplicate value detected on a unique field.",
                    embed=notif_embed,
                    ephemeral=True
                )
                return

            # Update draft
            existing_draft = self.cog.drafts.get(self.draft_key, {
                "answers": dict(self.prefill_answers) if self.edit_sub_id is not None else {},
                "timestamp": time.time(),
                "form_id": self.form["id"],
                "user_id": interaction.user.id,
                "edit_sub_id": self.edit_sub_id,
                "prefill_answers": dict(self.prefill_answers),
            })
            existing_draft["answers"].update(chunk_answers)
            existing_draft["timestamp"] = time.time()
            self.cog.drafts[self.draft_key] = existing_draft

            # Check if there are more pages
            if self.page < self.total_pages:
                view = FormMultiPageContinueView(
                    form=self.form,
                    next_page=self.page + 1,
                    total_pages=self.total_pages,
                    draft_key=self.draft_key,
                    cog=self.cog,
                    edit_sub_id=self.edit_sub_id,
                    prefill_answers=existing_draft.get("prefill_answers"),
                )
                await interaction.response.send_message(
                    f"✅ **Page {self.page} of {self.total_pages} saved!**\n"
                    f"Click **Continue to Next Page ➡️** to proceed, or **Start Over** to reset.",
                    view=view,
                    ephemeral=True
                )
            else:
                # Final page submitted!
                final_answers = existing_draft["answers"]
                self.cog.drafts.pop(self.draft_key, None)
                if self.edit_sub_id is not None:
                    await self.cog.finalize_edit_submission(interaction, self.form, self.edit_sub_id, final_answers)
                else:
                    await self.cog.finalize_submission(interaction, self.form, final_answers)
        except Exception as e:
            logger.exception("Error in FormPageModal.on_submit for form #%s: %s", self.form.get("id"), e)
            if not interaction.response.is_done():
                try:
                    await interaction.response.send_message("❌ An error occurred while saving your answers. Please try again.", ephemeral=True)
                except Exception:
                    pass


class FormMultiPageContinueView(discord.ui.View):
    """Ephemeral view shown between modal pages with Continue and Start Over buttons."""
    def __init__(
        self,
        form: Dict[str, Any],
        next_page: int,
        total_pages: int,
        draft_key: str,
        cog: "FormsCog",
        edit_sub_id: Optional[int] = None,
        prefill_answers: Optional[Dict[str, Any]] = None,
    ):
        super().__init__(timeout=600)  # 10 minute timeout
        self.form = form
        self.next_page = next_page
        self.total_pages = total_pages
        self.draft_key = draft_key
        self.cog = cog
        self.edit_sub_id = edit_sub_id
        self.prefill_answers = prefill_answers or {}

    @discord.ui.button(label="Continue to Next Page ➡️", style=discord.ButtonStyle.primary)
    async def continue_page(self, interaction: discord.Interaction, button: discord.ui.Button):
        try:
            if self.draft_key not in self.cog.drafts:
                await interaction.response.edit_message(
                    content="⌛ Your multi-page form session expired or was reset. Please click **Fill Form** on the form panel to start again.",
                    view=None
                )
                return

            # Retrieve all questions for this form
            questions = await self.cog.get_form_questions_fast(self.form["id"])
            chunk_size = 5
            start_idx = (self.next_page - 1) * chunk_size
            chunk = questions[start_idx:start_idx + chunk_size]

            if not chunk:
                await interaction.response.send_message("❌ Form questions could not be retrieved.", ephemeral=True)
                return

            current_total_pages = max(1, (len(questions) + chunk_size - 1) // chunk_size)
            modal = FormPageModal(
                form=self.form,
                questions_chunk=chunk,
                page=self.next_page,
                total_pages=current_total_pages,
                cog=self.cog,
                draft_key=self.draft_key,
                edit_sub_id=self.edit_sub_id,
                prefill_answers=self.prefill_answers,
            )
            await interaction.response.send_modal(modal)
        except Exception as e:
            logger.exception("Error in FormMultiPageContinueView.continue_page: %s", e)
            if not interaction.response.is_done():
                try:
                    await interaction.response.send_message("❌ An error occurred while opening the next page.", ephemeral=True)
                except Exception:
                    pass

    @discord.ui.button(label="🔄 Start Over", style=discord.ButtonStyle.danger)
    async def start_over(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.cog.drafts.pop(self.draft_key, None)
        await interaction.response.edit_message(
            content="🗑️ Your draft has been cleared. You can click **Fill Form** on the public panel to start again.",
            view=None
        )


class EditSubmissionSelect(discord.ui.Select):
    """Select menu allowing users with multiple editable submissions to pick which one to edit."""
    def __init__(self, form: Dict[str, Any], submissions: List[Dict[str, Any]], cog: "FormsCog"):
        self.form = form
        self.submissions_by_id = {sub["id"]: sub for sub in submissions}
        self.cog = cog

        options = []
        for sub in submissions[:25]:
            created = str(sub.get("created_at") or "")[:19]
            edits = int(sub.get("edit_count") or 0)
            edit_tag = f" • Edited {edits}x" if edits > 0 else ""
            desc = f"Submitted: {created}{edit_tag}"[:100]
            options.append(discord.SelectOption(
                label=f"Submission #{sub['id']}"[:100],
                value=str(sub["id"]),
                description=desc or "Click to edit this submission",
            ))

        super().__init__(
            placeholder="Choose a submission to edit...",
            min_values=1,
            max_values=1,
            options=options
        )

    async def callback(self, interaction: discord.Interaction):
        sub_id = int(self.values[0])
        sub = self.submissions_by_id.get(sub_id)
        if not sub:
            await interaction.response.send_message("❌ Selected submission could not be found.", ephemeral=True)
            return
        await self.cog.launch_edit_modal(interaction, self.form, sub)


class EditSubmissionSelectView(discord.ui.View):
    """Ephemeral view holding the submission picker dropdown."""
    def __init__(self, form: Dict[str, Any], submissions: List[Dict[str, Any]], cog: "FormsCog"):
        super().__init__(timeout=300)
        self.add_item(EditSubmissionSelect(form, submissions, cog))


# =============================================================================
# Review Modals (Approve, Reject, DM User)
# =============================================================================

class ApproveModal(discord.ui.Modal, title="Approve Submission"):
    note = discord.ui.TextInput(
        label="Reviewer Note (Optional)",
        style=discord.TextStyle.paragraph,
        placeholder="Enter an optional note or comment for the submitter...",
        required=False,
        max_length=500
    )

    def __init__(self, sub_id: int, form: Dict[str, Any], cog: "FormsCog"):
        super().__init__()
        self.sub_id = sub_id
        self.form = form
        self.cog = cog

    async def on_submit(self, interaction: discord.Interaction):
        await self.cog.process_approval(interaction, self.sub_id, self.form, self.note.value.strip())


class RejectModal(discord.ui.Modal, title="Reject Submission"):
    reason = discord.ui.TextInput(
        label="Rejection Reason",
        style=discord.TextStyle.paragraph,
        placeholder="Explain why this submission is being rejected...",
        required=True,
        max_length=500
    )

    def __init__(self, sub_id: int, form: Dict[str, Any], cog: "FormsCog"):
        super().__init__()
        self.sub_id = sub_id
        self.form = form
        self.cog = cog

    async def on_submit(self, interaction: discord.Interaction):
        await self.cog.process_rejection(interaction, self.sub_id, self.form, self.reason.value.strip())


class StaffDMModal(discord.ui.Modal, title="Send Official Staff DM"):
    message_content = discord.ui.TextInput(
        label="Direct Message Content",
        style=discord.TextStyle.paragraph,
        placeholder="Type the message you want the bot to DM to the submitter...",
        required=True,
        max_length=1000
    )

    def __init__(self, sub_id: int, form: Dict[str, Any], cog: "FormsCog"):
        super().__init__()
        self.sub_id = sub_id
        self.form = form
        self.cog = cog

    async def on_submit(self, interaction: discord.Interaction):
        await self.cog.process_staff_dm(interaction, self.sub_id, self.form, self.message_content.value.strip())


# =============================================================================
# Static/Dynamic Action View Helpers
# =============================================================================

def build_review_view(sub_id: int, disabled: bool = False) -> discord.ui.View:
    """Builds the 3 persistent review action buttons for a destination submission message."""
    view = discord.ui.View(timeout=None)
    view.add_item(DynamicFormReviewButton("approve", sub_id, label="Approve", style=discord.ButtonStyle.success, emoji="✅", disabled=disabled))
    view.add_item(DynamicFormReviewButton("reject", sub_id, label="Reject", style=discord.ButtonStyle.danger, emoji="❌", disabled=disabled))
    view.add_item(DynamicFormReviewButton("dm", sub_id, label="DM User", style=discord.ButtonStyle.secondary, emoji="💬", disabled=False))
    return view


def is_form_edit_allowed(form: Dict[str, Any]) -> bool:
    """Returns True if users are allowed to re-edit their submissions for this form."""
    val = form.get("allow_edit")
    return True if val is None else bool(val)


def build_duplicate_notification_embed(
    form: Dict[str, Any],
    conflicts: List[Dict[str, Any]],
    is_edit: bool = False,
) -> discord.Embed:
    """Builds the cancellation notification embed shown when unique field validation fails."""
    action_label = "Submission Update" if is_edit else "Form Submission"
    embed = discord.Embed(
        title=f"❌ {action_label} Cancelled — Duplicate Entry",
        description=(
            f"Your submission for **{form.get('title', 'Server Form')}** was cancelled because "
            "one or more unique fields already match an existing submission."
        ),
        color=0xEF4444,
        timestamp=datetime.now(timezone.utc),
    )
    for c in conflicts[:10]:
        val_preview = str(c.get("value") or "")[:100]
        embed.add_field(
            name=f"🔒 {c.get('label', 'Unique Field')}",
            value=f"Value `{val_preview}` has already been submitted by another entry.",
            inline=False,
        )
    embed.set_footer(text="Please retry with unique values.")
    return embed


def build_panel_embed_and_view(form: Dict[str, Any]) -> Tuple[discord.Embed, discord.ui.View]:
    """
    Builds the public Discord embed and action button representing the form's lifecycle state.
    States:
      1. Scheduled (Before opens_at): Yellow embed, opening countdown, disabled button ('🔒 Opens Soon').
      2. Open (Active window): Green embed, live closing countdown, enabled button ('📝 Fill Form').
      3. Closed (After closes_at or is_closed): Red embed, closed notice, disabled button ('🔒 Form Closed').
    """
    now = int(time.time())
    opens_at = form.get("opens_at")
    closes_at = form.get("closes_at")
    is_closed = bool(form.get("is_closed", False)) or not bool(form.get("is_enabled", True))

    title = form.get("title", "Server Form")
    description = form.get("description") or "Please fill out the form by clicking the button below."

    # Determine state
    if is_closed:
        state = "closed"
    elif opens_at and now < opens_at:
        state = "scheduled"
    elif closes_at and now >= closes_at:
        state = "closed"
    else:
        state = "open"

    view = discord.ui.View(timeout=None)

    if state == "scheduled":
        embed = discord.Embed(
            title=f"⏳ [Scheduled] {title}",
            description=f"{description}\n\n**Opens:** <t:{opens_at}:R> (<t:{opens_at}:F>)",
            color=0xF59E0B  # Amber/Yellow
        )
        embed.set_footer(text=f"Form ID: #{form['id']} • Opens Soon")
        view.add_item(DynamicFormOpenButton(form["id"], label="🔒 Opens Soon", style=discord.ButtonStyle.secondary, disabled=True))

    elif state == "open":
        timing_info = ""
        if closes_at:
            timing_info = f"\n\n**Closes:** <t:{closes_at}:R> (<t:{closes_at}:F>)"

        embed = discord.Embed(
            title=f"📝 {title}",
            description=f"{description}{timing_info}",
            color=0x10B981  # Emerald/Green
        )
        embed.set_footer(text=f"Form ID: #{form['id']} • Active")
        view.add_item(DynamicFormOpenButton(form["id"], label="📝 Fill Form", style=discord.ButtonStyle.primary, disabled=False))
        if is_form_edit_allowed(form):
            view.add_item(DynamicFormEditLatestButton(form["id"], label="✏️ Edit My Response", style=discord.ButtonStyle.secondary, disabled=False))

    else:  # closed
        embed = discord.Embed(
            title=f"🔒 [Closed] {title}",
            description=f"{description}\n\n*This form is currently closed to new submissions.*",
            color=0xEF4444  # Red
        )
        embed.set_footer(text=f"Form ID: #{form['id']} • Closed")
        view.add_item(DynamicFormOpenButton(form["id"], label="🔒 Form Closed", style=discord.ButtonStyle.secondary, disabled=True))

    return embed, view


def build_paginated_embeds(
    title: str,
    continued_title: str,
    color: int,
    fields: List[Tuple[str, str, bool]],
    description: Optional[str] = None,
    max_fields: int = 25,
    max_chars: int = 5500,
) -> List[discord.Embed]:
    """Splits embed fields across continuation embeds within Discord's 25-field and 6000-char limits."""
    embeds: List[discord.Embed] = []
    curr = discord.Embed(title=title[:256], description=description, color=color)
    embeds.append(curr)
    field_count = 0
    char_count = len(curr.title or "") + len(description or "")

    for name, value, inline in fields:
        safe_name = str(name)[:256] or "\u200b"
        safe_val = str(value)[:1024] or "\u200b"
        entry_len = len(safe_name) + len(safe_val)
        if field_count >= max_fields or (field_count > 0 and char_count + entry_len > max_chars):
            curr = discord.Embed(title=continued_title[:256], color=color)
            embeds.append(curr)
            field_count = 0
            char_count = len(curr.title or "")
        curr.add_field(name=safe_name, value=safe_val, inline=inline)
        field_count += 1
        char_count += entry_len

    return embeds


# =============================================================================
# FormsCog Implementation
# =============================================================================

class FormsCog(commands.Cog):
    """Complete Form Builder & Management Cog with DynamicItems and Web Dashboard Sync."""

    form_group = app_commands.Group(
        name="form",
        description="Form builder and submission management commands"
    )
    question_group = app_commands.Group(
        name="question",
        description="Manage custom form fields and questions",
        parent=form_group
    )

    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.db = FormsDB.get_instance()
        # In-memory drafts for multi-page forms: {draft_key: {"answers": dict, "timestamp": float, "form_id": int, "user_id": int}}
        self.drafts: Dict[str, Dict[str, Any]] = {}
        # User anti double-click debounce on open: {(form_id, user_id): float_timestamp}
        self.open_debounce: Dict[Tuple[int, int], float] = {}
        # User submission cooldown tracking (updated only upon final submission): {(form_id, user_id): float_timestamp}
        self.cooldowns: Dict[Tuple[int, int], float] = {}
        # High-concurrency in-memory form & questions cache: {form_id: {"form": dict, "questions": list, "timestamp": float}}
        self._form_cache: Dict[int, Dict[str, Any]] = {}

    def invalidate_cache(self, form_id: int):
        """Invalidates in-memory cache for a form when updated from dashboard or commands."""
        self._form_cache.pop(form_id, None)

    async def get_form_questions_fast(self, form_id: int) -> List[Dict[str, Any]]:
        """Retrieves questions with caching to avoid redundant database reads during multi-page pagination."""
        now = time.time()
        cached = self._form_cache.get(form_id)
        if cached and (now - cached.get("timestamp", 0)) < 30:
            return cached["questions"]
        questions = await self.db.get_questions(form_id)
        if cached:
            cached["questions"] = questions
            cached["timestamp"] = now
        return questions

    async def cog_load(self):
        """Initializes database, registers persistent dynamic items, and starts lifecycle task."""
        await self.db.init_db()
        self.bot.add_dynamic_items(
            DynamicFormOpenButton,
            DynamicFormReviewButton,
            DynamicFormEditLatestButton,
            DynamicFormEditSubmissionButton,
        )
        if not self.forms_lifecycle_task.is_running():
            self.forms_lifecycle_task.start()
        logger.info("[OK] FormsCog loaded, dynamic items registered, and 30s lifecycle task started.")

    async def cog_unload(self):
        if self.forms_lifecycle_task.is_running():
            self.forms_lifecycle_task.cancel()
        logger.info("[OK] FormsCog unloaded.")

    # =========================================================================
    # Lifecycle Supervisor: @tasks.loop(seconds=30)
    # =========================================================================

    @tasks.loop(seconds=30.0)
    async def forms_lifecycle_task(self):
        """
        Background supervisor that:
        1. Purges stale multi-page in-memory drafts older than 15 minutes.
        2. Purges stale open debounces and cooldowns.
        3. Updates scheduled forms to 'Open' when opens_at arrives.
        4. Updates active forms to 'Closed' when closes_at arrives and automatically delivers the final CSV report.
        """
        now = time.time()
        now_int = int(now)

        # 1. Purge stale in-memory drafts (> 15 minutes)
        stale_keys = [k for k, v in self.drafts.items() if now - v.get("timestamp", 0) > 900]
        for k in stale_keys:
            self.drafts.pop(k, None)

        # Purge stale open debounces (> 60 seconds)
        stale_debounces = [k for k, ts in self.open_debounce.items() if now - ts > 60]
        for k in stale_debounces:
            self.open_debounce.pop(k, None)

        # Purge stale cooldowns (> 3600 seconds)
        stale_cds = [k for k, ts in self.cooldowns.items() if now - ts > 3600]
        for k in stale_cds:
            self.cooldowns.pop(k, None)

        # Purge stale cache entries (> 120 seconds)
        stale_cache = [fid for fid, data in self._form_cache.items() if now - data.get("timestamp", 0) > 120]
        for fid in stale_cache:
            self._form_cache.pop(fid, None)

        # 2. Check scheduled forms that are due to open
        try:
            due_opens = await self.db.get_due_open_forms(now_int)
            for form in due_opens:
                self.invalidate_cache(form["id"])
                await self.refresh_panel_message(form)
                await self.db.mark_open_panel_synced(form["id"])
        except Exception as e:
            logger.error("Error refreshing scheduled forms: %s", e)

        # 3. Check active forms that are due to close
        try:
            due_closes = await self.db.get_due_close_forms(now_int)
            for form in due_closes:
                # Mark form closed in DB and invalidate cached copy immediately
                await self.db.set_form_closed(form["guild_id"], form["id"], is_closed=True)
                self.invalidate_cache(form["id"])
                form["is_closed"] = 1
                await self.refresh_panel_message(form)

                # Send automatic final report to dest_channel_id if not yet sent
                if not form.get("closed_report_sent"):
                    await self.send_closed_report(form)
        except Exception as e:
            logger.error("Error managing expired forms: %s", e)

    @forms_lifecycle_task.before_loop
    async def before_lifecycle_task(self):
        try:
            await self.bot.wait_until_ready()
        except RuntimeError:
            pass

    async def refresh_panel_message(self, form: Dict[str, Any]) -> bool:
        """Edits the published Discord panel message with updated lifecycle embed & button."""
        channel_id = form.get("panel_channel_id")
        message_id = form.get("panel_message_id")
        if not channel_id or not message_id:
            return False

        channel = self.bot.get_channel(channel_id)
        if not channel:
            try:
                channel = await self.bot.fetch_channel(channel_id)
            except Exception:
                return False

        if not hasattr(channel, "fetch_message"):
            return False

        try:
            msg = await channel.fetch_message(message_id)
            embed, view = build_panel_embed_and_view(form)
            await msg.edit(embed=embed, view=view)
            return True
        except discord.NotFound:
            # Message was deleted in Discord; clear stale panel_message_id so dashboard reflects true state
            try:
                await self.db.update_form(form["guild_id"], form["id"], panel_message_id=None)
                self.invalidate_cache(form["id"])
            except Exception:
                pass
            return False
        except Exception as e:
            logger.warning("Could not refresh panel message #%s: %s", message_id, e)
            return False

    async def unpublish_panel_message(
        self,
        guild_id: int,
        channel_id: Optional[int],
        message_id: Optional[int],
    ) -> bool:
        """Deletes a published Discord panel message if it still exists."""
        if not channel_id or not message_id:
            return False
        guild = self.bot.get_guild(guild_id)
        if not guild:
            return False
        ch = await self._resolve_guild_channel(guild, channel_id)
        if not ch or not hasattr(ch, "fetch_message"):
            return False
        try:
            msg = await ch.fetch_message(message_id)
            await msg.delete()
            return True
        except discord.NotFound:
            return True
        except Exception as e:
            logger.warning("Could not delete panel message #%s in channel #%s: %s", message_id, channel_id, e)
            return False

    async def move_or_publish_panel(
        self,
        form: Dict[str, Any],
        target_channel_id: int,
        old_channel_id: Optional[int] = None,
        old_message_id: Optional[int] = None,
    ) -> Dict[str, Any]:
        """
        Publishes a form panel to target_channel_id, or moves/updates an existing panel cleanly:
        - Same channel: edits existing message in-place (re-posts if manually deleted).
        - Different channel: deletes old message from old_channel_id, posts in target_channel_id, and updates DB.
        """
        guild_id = form["guild_id"]
        form_id = form["id"]
        guild = self.bot.get_guild(guild_id)
        if not guild:
            return {"success": False, "error": "Guild not connected"}

        target_ch = await self._resolve_guild_channel(guild, target_channel_id)
        if not target_ch or not hasattr(target_ch, "send"):
            return {"success": False, "error": "Target channel not found in this guild"}

        channel_changed = bool(old_message_id and old_channel_id and old_channel_id != target_channel_id)

        questions = await self.db.get_questions(form_id)
        if not questions:
            if channel_changed:
                await self.unpublish_panel_message(guild_id, old_channel_id, old_message_id)
                await self.db.update_form(guild_id, form_id, panel_message_id=None)
                self.invalidate_cache(form_id)
            return {"success": False, "error": "Cannot publish form without any questions. Add questions first."}

        embed, view = build_panel_embed_and_view(form)
        msg = None

        if old_message_id and not channel_changed and (old_channel_id == target_channel_id or old_channel_id is None):
            if hasattr(target_ch, "fetch_message"):
                try:
                    existing_msg = await target_ch.fetch_message(old_message_id)
                    await existing_msg.edit(embed=embed, view=view)
                    msg = existing_msg
                except (discord.NotFound, discord.HTTPException):
                    msg = None

        if channel_changed:
            await self.unpublish_panel_message(guild_id, old_channel_id, old_message_id)

        if not msg:
            try:
                msg = await target_ch.send(embed=embed, view=view)
            except Exception as e:
                if channel_changed:
                    await self.db.update_form(guild_id, form_id, panel_message_id=None)
                    self.invalidate_cache(form_id)
                return {"success": False, "error": f"Failed to send panel message: {e}"}

        await self.db.update_panel_message(form_id, target_ch.id, msg.id)
        self.invalidate_cache(form_id)
        return {
            "success": True,
            "channel_name": getattr(target_ch, "name", str(target_ch.id)),
            "message_id": str(msg.id),
            "jump_url": getattr(msg, "jump_url", ""),
        }

    async def send_closed_report(self, form: Dict[str, Any]):
        """Generates and delivers the final CSV report to dest_channel_id when a timed form expires."""
        dest_ch_id = form.get("dest_channel_id")
        if not dest_ch_id:
            return

        channel = self.bot.get_channel(dest_ch_id)
        if not channel:
            try:
                channel = await self.bot.fetch_channel(dest_ch_id)
            except Exception:
                return

        try:
            questions = await self.db.get_questions(form["id"])
            submissions = await self.db.list_submissions(form["guild_id"], form["id"], limit=5000)
            csv_bytes = await asyncio.to_thread(generate_csv_bytes, form, questions, submissions)
            file_name = f"form_{form['id']}_final_report.csv"
            discord_file = discord.File(fp=csv_bytes, filename=file_name)

            await channel.send(
                content=f"📊 **Form Closed:** The submission window for **{form['title']}** has ended. Attached is the final submissions report ({len(submissions)} entries).",
                file=discord_file,
                allowed_mentions=discord.AllowedMentions.none()
            )
            await self.db.mark_closed_report_sent(form["id"])
            logger.info("Delivered final CSV report for Form #%d to channel #%d", form["id"], dest_ch_id)
        except Exception as e:
            logger.error("Failed to send closed form report for Form #%d: %s", form["id"], e)

    async def _resolve_guild_channel(self, guild: discord.Guild, channel_id: Optional[int]):
        """Resolves a guild channel from cache with fetch_channel fallback."""
        if not channel_id:
            return None
        ch = guild.get_channel(channel_id)
        if not ch and hasattr(guild, "fetch_channel"):
            try:
                ch = await guild.fetch_channel(channel_id)
            except Exception:
                ch = None
        return ch

    async def _send_interaction_reply(
        self,
        interaction: Optional[discord.Interaction],
        message: str,
        view: Optional[discord.ui.View] = None,
        embed: Optional[discord.Embed] = None,
    ) -> None:
        """Sends an ephemeral interaction reply safely whether deferred or not."""
        if interaction is None:
            return
        kwargs: Dict[str, Any] = {"ephemeral": True}
        if view is not None:
            kwargs["view"] = view
        if embed is not None:
            kwargs["embed"] = embed
        if interaction.response.is_done():
            await interaction.followup.send(message, **kwargs)
        else:
            await interaction.response.send_message(message, **kwargs)

    async def _get_form_and_questions_cached(self, form_id: int) -> Tuple[Optional[Dict[str, Any]], List[Dict[str, Any]]]:
        """Fetches form metadata and questions with a 30-second in-memory cache."""
        now = int(time.time())
        cached_data = self._form_cache.get(form_id)
        if cached_data and (now - cached_data.get("timestamp", 0)) < 30:
            return cached_data["form"], cached_data["questions"]

        form = await self.db.get_form_any(form_id)
        if form:
            questions = await self.db.get_questions(form_id)
            self._form_cache[form_id] = {
                "form": form,
                "questions": questions,
                "timestamp": now,
            }
            return form, questions
        return None, []

    def _validate_form_open_state(self, form: Optional[Dict[str, Any]], guild_id: int) -> Optional[str]:
        """Returns an ephemeral error message if the form is missing, cross-guild, closed, or outside schedule."""
        if not form:
            return "❌ This form no longer exists."
        if form["guild_id"] != guild_id:
            return "❌ Access denied: Form does not belong to this server."
        if bool(form.get("is_closed", False)) or not bool(form.get("is_enabled", True)):
            return "🔒 This form is currently closed to new submissions."
        now = int(time.time())
        opens_at = form.get("opens_at")
        if opens_at and now < opens_at:
            return f"⏳ This form is not open yet. It opens <t:{opens_at}:R> (<t:{opens_at}:F>)."
        closes_at = form.get("closes_at")
        if closes_at and now >= closes_at:
            return f"🔒 This form closed <t:{closes_at}:R>."
        return None

    def _build_submission_embeds(
        self,
        form: Dict[str, Any],
        questions: List[Dict[str, Any]],
        sub_id: int,
        user: Any,
        answers: Dict[str, Any],
        review_enabled: bool,
        edit_count: int = 0,
    ) -> List[discord.Embed]:
        """Builds destination channel embed(s) for a new or edited submission."""
        embed_color = 0xF59E0B if review_enabled else 0x10B981
        status_text = "⏳ Pending Review" if review_enabled else "✅ Submitted"
        title_prefix = "✏️ Edited Submission" if edit_count > 0 else "📋 New Submission"

        embeds: List[discord.Embed] = []
        first_embed = discord.Embed(
            title=f"{title_prefix}: {form['title']} (ID: #{sub_id})",
            color=embed_color,
            timestamp=datetime.now(timezone.utc)
        )
        avatar_url = str(user.display_avatar.url) if getattr(user, "display_avatar", None) else None
        first_embed.set_author(name=f"{user.name} ({user.id})", icon_url=avatar_url)
        first_embed.add_field(name="Status", value=f"**{status_text}**", inline=True)
        first_embed.add_field(name="Submitter", value=f"{getattr(user, 'mention', user.name)}", inline=True)

        curr_embed = first_embed
        embeds.append(curr_embed)
        current_field_count = 2
        current_chars = len(curr_embed.title or "") + len(str(user.name)) + len(status_text) + len(str(getattr(user, "mention", user.name))) + 50

        for idx, q in enumerate(questions, start=1):
            ans = answers.get(str(q["id"]))
            if ans is None:
                ans = answers.get(q["id"])
            if not ans:
                ans = "*[No answer provided]*"
            safe_ans = str(ans)[:1000] if ans else "*[Empty]*"
            field_name = f"Q{idx}: {q['label'][:45]}"
            field_len = len(field_name) + len(safe_ans)

            if current_field_count >= 23 or (current_chars + field_len > 5500):
                curr_embed = discord.Embed(
                    title=f"📋 Submission #{sub_id} (Continued)",
                    color=embed_color
                )
                embeds.append(curr_embed)
                current_field_count = 0
                current_chars = len(curr_embed.title or "")

            curr_embed.add_field(name=field_name, value=safe_ans, inline=False)
            current_field_count += 1
            current_chars += field_len

        footer_text = f"Form #{form['id']} • Submission #{sub_id}"
        if edit_count > 0:
            footer_text += f" • Edited {edit_count}x"
        embeds[-1].set_footer(text=footer_text)
        return embeds

    # =========================================================================
    # User Interaction Handlers (Modal Launch, Multi-Page & Re-Edit)
    # =========================================================================

    async def handle_form_open_interaction(self, interaction: discord.Interaction, form_id: int):
        """Triggered when a user clicks 'Fill Form' on any published Discord panel."""
        guild = interaction.guild
        user = interaction.user
        if not guild:
            await interaction.response.send_message("❌ Forms can only be completed within a server.", ephemeral=True)
            return

        now = int(time.time())
        debounce_key = (form_id, user.id)

        # 1. Anti double-click debounce (3 seconds) to prevent duplicate modal popups
        last_open_click = self.open_debounce.get(debounce_key, 0)
        if (now - last_open_click) < 3:
            if not interaction.response.is_done():
                await interaction.response.send_message("⏳ Opening form, please wait a moment...", ephemeral=True)
            return

        # 2. Fast Cache Lookup & State Validation
        form, questions = await self._get_form_and_questions_cached(form_id)
        err = self._validate_form_open_state(form, guild.id)
        if err:
            await interaction.response.send_message(err, ephemeral=True)
            return
        assert form is not None

        # 3. Check Submission Cooldown Guard (in-memory with DB fallback across restarts)
        cooldown = form.get("cooldown_seconds") or 0
        if cooldown > 0:
            last_submission = self.cooldowns.get(debounce_key, 0.0)
            if last_submission == 0.0:
                last_dt = await self.db.get_last_user_submission_time(form_id, user.id)
                if last_dt is not None:
                    last_submission = last_dt.timestamp()
                    self.cooldowns[debounce_key] = last_submission
            elapsed = time.time() - last_submission
            if last_submission > 0 and elapsed < cooldown:
                remaining = max(1, int(cooldown - elapsed))
                await interaction.response.send_message(f"⏳ You recently submitted this form. Please wait **{remaining}s** before submitting again.", ephemeral=True)
                return

        # 4. Max Submissions Per User Guard (offer Edit shortcut if allow_edit enabled)
        max_subs = form.get("max_submissions_per_user") or 0
        if max_subs > 0:
            count = await self.db.count_user_submissions(form_id, user.id)
            if count >= max_subs:
                if is_form_edit_allowed(form):
                    editable = await self.db.get_user_editable_submissions(form_id, user.id, guild.id)
                    if editable:
                        edit_view = discord.ui.View(timeout=300)
                        edit_view.add_item(DynamicFormEditLatestButton(form_id, label="✏️ Edit My Response", style=discord.ButtonStyle.primary))
                        await interaction.response.send_message(
                            f"❌ You have reached the maximum allowed submissions for this form ({max_subs}).\n"
                            "You can click **✏️ Edit My Response** below to update your existing submission.",
                            view=edit_view,
                            ephemeral=True
                        )
                        return
                await interaction.response.send_message(f"❌ You have reached the maximum allowed submissions for this form ({max_subs}).", ephemeral=True)
                return

        if not questions:
            await interaction.response.send_message("⚠️ This form has no questions configured yet. Please notify server staff.", ephemeral=True)
            return

        # Record open debounce timestamp
        self.open_debounce[debounce_key] = now

        # 5. Modal chunking (1-5 questions vs 6+ chained multi-page)
        chunk_size = 5
        total_questions = len(questions)
        total_pages = (total_questions + chunk_size - 1) // chunk_size

        draft_key = f"{form_id}:{user.id}"
        first_chunk = questions[0:chunk_size]
        modal = FormPageModal(
            form=form,
            questions_chunk=first_chunk,
            page=1,
            total_pages=total_pages,
            cog=self,
            draft_key=draft_key
        )
        await interaction.response.send_modal(modal)

    async def handle_form_edit_latest_interaction(self, interaction: discord.Interaction, form_id: int):
        """Triggered when a user clicks 'Edit My Response' on the panel or max-submissions notice."""
        guild = interaction.guild
        user = interaction.user
        if not guild:
            await interaction.response.send_message("❌ Forms can only be edited within a server.", ephemeral=True)
            return

        form, questions = await self._get_form_and_questions_cached(form_id)
        err = self._validate_form_open_state(form, guild.id)
        if err:
            await interaction.response.send_message(err, ephemeral=True)
            return
        assert form is not None

        if not is_form_edit_allowed(form):
            await interaction.response.send_message("🔒 Submission editing is disabled for this form.", ephemeral=True)
            return

        if not questions:
            await interaction.response.send_message("⚠️ This form has no questions configured.", ephemeral=True)
            return

        editable_subs = await self.db.get_user_editable_submissions(form_id, user.id, guild.id)
        if not editable_subs:
            total_count = await self.db.count_user_submissions(form_id, user.id)
            if total_count > 0:
                await interaction.response.send_message(
                    "ℹ️ Your submission(s) for this form have already been reviewed (approved/rejected) and can no longer be edited.",
                    ephemeral=True
                )
            else:
                await interaction.response.send_message(
                    "ℹ️ You haven't submitted this form yet. Click **📝 Fill Form** to create a submission first.",
                    ephemeral=True
                )
            return

        if len(editable_subs) == 1:
            await self.launch_edit_modal(interaction, form, editable_subs[0], questions=questions)
            return

        view = EditSubmissionSelectView(form, editable_subs, self)
        await interaction.response.send_message(
            f"✏️ You have **{len(editable_subs)}** editable submissions for **{form['title']}**. Choose which one to update:",
            view=view,
            ephemeral=True
        )

    async def handle_form_edit_submission_interaction(self, interaction: discord.Interaction, sub_id: int):
        """Triggered when a user clicks 'Edit Submission' for a specific submission ID."""
        guild = interaction.guild
        user = interaction.user
        if not guild:
            await interaction.response.send_message("❌ Forms can only be edited within a server.", ephemeral=True)
            return

        sub = await self.db.get_submission(sub_id, guild_id=guild.id)
        if not sub or sub["user_id"] != user.id:
            await interaction.response.send_message("❌ Submission not found or you do not have permission to edit it.", ephemeral=True)
            return

        if sub.get("status") not in ("submitted", "pending"):
            await interaction.response.send_message(
                f"ℹ️ This submission has already been **{str(sub.get('status')).upper()}** and can no longer be edited.",
                ephemeral=True
            )
            return

        form, questions = await self._get_form_and_questions_cached(sub["form_id"])
        err = self._validate_form_open_state(form, guild.id)
        if err:
            await interaction.response.send_message(err, ephemeral=True)
            return
        assert form is not None

        if not is_form_edit_allowed(form):
            await interaction.response.send_message("🔒 Submission editing is disabled for this form.", ephemeral=True)
            return

        await self.launch_edit_modal(interaction, form, sub, questions=questions)

    async def launch_edit_modal(
        self,
        interaction: discord.Interaction,
        form: Dict[str, Any],
        sub: Dict[str, Any],
        questions: Optional[List[Dict[str, Any]]] = None,
    ):
        """Launches a pre-filled FormPageModal (page 1) to edit an existing submission."""
        if questions is None:
            questions = await self.get_form_questions_fast(form["id"])
        if not questions:
            await interaction.response.send_message("⚠️ This form has no questions configured.", ephemeral=True)
            return

        chunk_size = 5
        total_pages = (len(questions) + chunk_size - 1) // chunk_size
        draft_key = f"edit:{sub['id']}:{interaction.user.id}"
        self.drafts.pop(draft_key, None)

        modal = FormPageModal(
            form=form,
            questions_chunk=questions[0:chunk_size],
            page=1,
            total_pages=total_pages,
            cog=self,
            draft_key=draft_key,
            edit_sub_id=sub["id"],
            prefill_answers=sub.get("answers") or {},
        )
        await interaction.response.send_modal(modal)

    async def finalize_submission(self, interaction: discord.Interaction, form: Dict[str, Any], answers: Dict[str, Any]):
        """Processes final submission, atomically enforces unique fields, inserts DB record, and posts destination embed."""
        if interaction is not None and not interaction.response.is_done():
            await interaction.response.defer(ephemeral=True)

        guild = interaction.guild
        user = interaction.user
        if not guild:
            return

        review_enabled = bool(form.get("review_enabled", False))
        status = "pending" if review_enabled else "submitted"

        # Atomically validate unique fields and insert submission record into database
        sub_id, conflicts = await self.db.create_submission_atomic(
            form_id=form["id"],
            guild_id=guild.id,
            user_id=user.id,
            user_name=str(user.name),
            user_discriminator=str(getattr(user, "discriminator", "0") or "0"),
            user_avatar_url=str(user.display_avatar.url) if getattr(user, "display_avatar", None) else None,
            answers=answers,
            status=status
        )

        if conflicts or sub_id is None:
            notif_embed = build_duplicate_notification_embed(form, conflicts, is_edit=False)
            await self._send_interaction_reply(
                interaction,
                "⚠️ **Submission Cancelled:** Duplicate value detected on a unique field.",
                embed=notif_embed,
            )
            return

        # Record submission cooldown only after submission succeeds!
        self.cooldowns[(form["id"], user.id)] = time.time()

        # Build destination channel embed
        dest_ch_id = form.get("dest_channel_id")
        dest_channel = await self._resolve_guild_channel(guild, dest_ch_id)

        if dest_channel and hasattr(dest_channel, "send"):
            questions = await self.db.get_questions(form["id"])
            embeds = self._build_submission_embeds(
                form=form,
                questions=questions,
                sub_id=sub_id,
                user=user,
                answers=answers,
                review_enabled=review_enabled,
                edit_count=0,
            )
            review_view = build_review_view(sub_id) if review_enabled else None

            try:
                dest_msg = await dest_channel.send(
                    embeds=embeds,
                    view=review_view,
                    allowed_mentions=discord.AllowedMentions.none()
                )
                msg_id = getattr(dest_msg, "id", None)
                if isinstance(msg_id, int):
                    await self.db.update_submission_dest_msg(sub_id, msg_id)
            except Exception as e:
                logger.error("Failed to post submission to dest_channel #%s: %s", dest_ch_id, e)

        # Reply to user (attach Edit Submission button when allow_edit is enabled)
        if review_enabled:
            reply_msg = f"🎉 **Thank you!** Your submission (`#{sub_id}`) for **{form['title']}** has been received and is pending staff review."
        else:
            reply_msg = f"🎉 **Thank you!** Your submission (`#{sub_id}`) for **{form['title']}** has been recorded successfully."

        reply_view = None
        if is_form_edit_allowed(form):
            reply_view = discord.ui.View(timeout=None)
            reply_view.add_item(DynamicFormEditSubmissionButton(sub_id, label="✏️ Edit Submission", style=discord.ButtonStyle.secondary))

        await self._send_interaction_reply(interaction, reply_msg, view=reply_view)

    async def finalize_edit_submission(
        self,
        interaction: discord.Interaction,
        form: Dict[str, Any],
        sub_id: int,
        new_answers: Dict[str, Any],
    ):
        """Processes a user's submission re-edit: atomically updates DB and edits destination message in-place."""
        if interaction is not None and not interaction.response.is_done():
            await interaction.response.defer(ephemeral=True)

        guild = interaction.guild
        user = interaction.user
        if not guild:
            return

        err = self._validate_form_open_state(form, guild.id)
        if err:
            await self._send_interaction_reply(interaction, err)
            return

        if not is_form_edit_allowed(form):
            await self._send_interaction_reply(interaction, "🔒 Submission editing is disabled for this form.")
            return

        ok, conflicts, reason = await self.db.update_submission_answers(sub_id, guild.id, user.id, new_answers)
        if not ok:
            if reason == "duplicate":
                notif_embed = build_duplicate_notification_embed(form, conflicts, is_edit=True)
                await self._send_interaction_reply(
                    interaction,
                    "⚠️ **Edit Cancelled:** Duplicate value detected on a unique field. Your previous submission was kept unchanged.",
                    embed=notif_embed,
                )
            elif reason == "reviewed":
                await self._send_interaction_reply(
                    interaction,
                    "ℹ️ This submission has already been reviewed and can no longer be edited."
                )
            else:
                await self._send_interaction_reply(interaction, "❌ Could not update submission. Please try again.")
            return

        updated_sub = await self.db.get_submission(sub_id, guild_id=guild.id)
        if not updated_sub:
            await self._send_interaction_reply(interaction, "❌ Submission record could not be reloaded.")
            return

        review_enabled = bool(form.get("review_enabled", False))
        dest_ch_id = form.get("dest_channel_id")
        dest_channel = await self._resolve_guild_channel(guild, dest_ch_id)
        if dest_channel and hasattr(dest_channel, "send"):
            questions = await self.db.get_questions(form["id"])
            embeds = self._build_submission_embeds(
                form=form,
                questions=questions,
                sub_id=sub_id,
                user=user,
                answers=updated_sub.get("answers") or new_answers,
                review_enabled=review_enabled,
                edit_count=int(updated_sub.get("edit_count") or 1),
            )
            review_view = build_review_view(sub_id) if review_enabled else None

            dest_msg_id = updated_sub.get("dest_message_id")
            edited_in_place = False
            if dest_msg_id and hasattr(dest_channel, "fetch_message"):
                try:
                    dest_msg = await dest_channel.fetch_message(dest_msg_id)
                    await dest_msg.edit(embeds=embeds, view=review_view)
                    edited_in_place = True
                except Exception as e:
                    logger.warning("Could not edit destination message #%s in-place: %s", dest_msg_id, e)

            if not edited_in_place:
                try:
                    new_msg = await dest_channel.send(
                        embeds=embeds,
                        view=review_view,
                        allowed_mentions=discord.AllowedMentions.none()
                    )
                    new_msg_id = getattr(new_msg, "id", None)
                    if isinstance(new_msg_id, int):
                        await self.db.update_submission_dest_msg(sub_id, new_msg_id)
                except Exception as e:
                    logger.error("Failed to post updated submission to dest_channel #%s: %s", dest_ch_id, e)

        reply_view = discord.ui.View(timeout=None)
        reply_view.add_item(DynamicFormEditSubmissionButton(sub_id, label="✏️ Edit Again", style=discord.ButtonStyle.secondary))
        await self._send_interaction_reply(
            interaction,
            f"✅ **Submission Updated!** Your response (`#{sub_id}`) for **{form['title']}** has been updated successfully.",
            view=reply_view,
        )

    # =========================================================================
    # Review System Callbacks & Security Checks
    # =========================================================================

    async def _check_staff_reviewer(self, interaction: discord.Interaction) -> bool:
        """Verifies that the user has staff/moderation authority to review submissions."""
        member = interaction.user
        if not isinstance(member, discord.Member):
            return False
        perms = member.guild_permissions
        if perms.administrator or perms.manage_guild or perms.manage_messages:
            return True
        return False

    async def handle_form_review_interaction(self, interaction: discord.Interaction, action: str, sub_id: int):
        """Handles clicks on persistent review buttons (Approve, Reject, DM)."""
        if not await self._check_staff_reviewer(interaction):
            await interaction.response.send_message("❌ You do not have permission to review form submissions.", ephemeral=True)
            return

        sub = await self.db.get_submission(sub_id)
        if not sub:
            await interaction.response.send_message("❌ Submission record could not be found.", ephemeral=True)
            return

        form = await self.db.get_form(sub["guild_id"], sub["form_id"])
        if not form:
            await interaction.response.send_message("❌ Associated form could not be found.", ephemeral=True)
            return

        # Check existing review status for approve/reject
        if action in ("approve", "reject") and sub.get("status") in ("approved", "rejected"):
            await interaction.response.send_message(
                f"ℹ️ This submission has already been reviewed as **{sub['status'].upper()}** by {sub.get('reviewer_name') or 'staff'}.",
                ephemeral=True
            )
            return

        if action == "approve":
            await interaction.response.send_modal(ApproveModal(sub_id, form, self))
        elif action == "reject":
            await interaction.response.send_modal(RejectModal(sub_id, form, self))
        elif action == "dm":
            await interaction.response.send_modal(StaffDMModal(sub_id, form, self))

    async def process_approval(
        self,
        interaction: Optional[discord.Interaction],
        sub_id: int,
        form: Dict[str, Any],
        note: str,
        reviewer_user: Optional[discord.User | discord.Member] = None
    ) -> bool:
        """
        Processes submission approval: updates DB, updates destination message embed,
        disables approve/reject buttons, assigns approved_role_id with role hierarchy checks, and DMs submitter.
        """
        if interaction is not None and not interaction.response.is_done():
            await interaction.response.defer(ephemeral=True)

        reviewer = reviewer_user or (interaction.user if interaction else None)
        reviewer_name = getattr(reviewer, "name", "Staff Reviewer")
        guild = (interaction.guild if interaction else None) or self.bot.get_guild(form["guild_id"])
        if not guild:
            await self._send_interaction_reply(interaction, "❌ Server context unavailable.")
            return False

        # Guard against missing or already-reviewed submissions (race condition / duplicate API calls)
        sub = await self.db.get_submission(sub_id)
        if not sub:
            await self._send_interaction_reply(interaction, "❌ Submission record could not be found.")
            return False
        if sub.get("status") in ("approved", "rejected"):
            await self._send_interaction_reply(
                interaction,
                f"ℹ️ This submission has already been reviewed as **{sub['status'].upper()}** by {sub.get('reviewer_name') or 'staff'}."
            )
            return False

        # 1. Update DB
        await self.db.update_submission_status(
            sub_id=sub_id,
            status="approved",
            reviewer_id=getattr(reviewer, "id", 0),
            reviewer_name=reviewer_name,
            review_note=note or None
        )

        sub = await self.db.get_submission(sub_id)
        if not sub:
            return False

        # 2. Role Hierarchy & Privilege Escalation Guard
        role_assigned = False
        approved_role_id = form.get("approved_role_id")
        if approved_role_id:
            role = guild.get_role(approved_role_id)
            if role:
                bot_top = guild.me.top_role if guild.me else None
                # Verify bot role hierarchy and danger flags
                if bot_top and role.position < bot_top.position and not role.permissions.administrator and not role.permissions.manage_guild:
                    member = guild.get_member(sub["user_id"])
                    if not member:
                        try:
                            member = await guild.fetch_member(sub["user_id"])
                        except (discord.NotFound, discord.HTTPException):
                            member = None
                    if member:
                        try:
                            await member.add_roles(role, reason=f"Form #{form['id']} submission #{sub_id} approved by {reviewer_name}")
                            role_assigned = True
                        except Exception as e:
                            logger.error("Could not assign approved role to %s: %s", member.id, e)

        # 3. Update Destination Message Embed
        dest_msg_id = sub.get("dest_message_id")
        dest_ch_id = form.get("dest_channel_id")
        if dest_ch_id and dest_msg_id:
            ch = await self._resolve_guild_channel(guild, dest_ch_id)
            if ch and hasattr(ch, "fetch_message"):
                try:
                    msg = await ch.fetch_message(dest_msg_id)
                    if msg.embeds:
                        embed = msg.embeds[0]
                        embed.color = 0x10B981  # Green
                        # Update status field
                        for i, f in enumerate(embed.fields):
                            if f.name.lower() == "status":
                                embed.set_field_at(i, name="Status", value=f"**✅ Approved by {reviewer_name}**", inline=True)
                        if note:
                            embed.add_field(name="Reviewer Note", value=note[:1000], inline=False)
                        # Disable approve and reject buttons, keep DM enabled
                        new_view = build_review_view(sub_id, disabled=True)
                        await msg.edit(embed=embed, view=new_view)
                except Exception as e:
                    logger.warning("Could not update destination embed #%s: %s", dest_msg_id, e)

        # 4. DM Submitter
        try:
            submitter = await self.bot.fetch_user(sub["user_id"])
            if submitter:
                dm_text = f"🎉 **Good news!** Your submission for **{form['title']}** in **{guild.name}** has been **Approved**!"
                if note:
                    dm_text += f"\n**Staff Note:** {note}"
                if role_assigned:
                    dm_text += "\n✨ The corresponding server role has been granted to your account."
                await submitter.send(dm_text)
        except Exception:
            pass  # User has DMs disabled

        await self._send_interaction_reply(interaction, f"✅ Submission **#{sub_id}** approved successfully.")
        return True

    async def process_rejection(
        self,
        interaction: Optional[discord.Interaction],
        sub_id: int,
        form: Dict[str, Any],
        reason: str,
        reviewer_user: Optional[discord.User | discord.Member] = None
    ) -> bool:
        """
        Processes submission rejection: updates DB, updates destination message embed,
        disables approve/reject buttons, and sends DM with rejection reason.
        """
        if interaction is not None and not interaction.response.is_done():
            await interaction.response.defer(ephemeral=True)

        reviewer = reviewer_user or (interaction.user if interaction else None)
        reviewer_name = getattr(reviewer, "name", "Staff Reviewer")
        guild = (interaction.guild if interaction else None) or self.bot.get_guild(form["guild_id"])
        if not guild:
            await self._send_interaction_reply(interaction, "❌ Server context unavailable.")
            return False

        # Guard against missing or already-reviewed submissions
        sub = await self.db.get_submission(sub_id)
        if not sub:
            await self._send_interaction_reply(interaction, "❌ Submission record could not be found.")
            return False
        if sub.get("status") in ("approved", "rejected"):
            await self._send_interaction_reply(
                interaction,
                f"ℹ️ This submission has already been reviewed as **{sub['status'].upper()}** by {sub.get('reviewer_name') or 'staff'}."
            )
            return False

        # 1. Update DB
        await self.db.update_submission_status(
            sub_id=sub_id,
            status="rejected",
            reviewer_id=getattr(reviewer, "id", 0),
            reviewer_name=reviewer_name,
            review_note=reason
        )

        sub = await self.db.get_submission(sub_id)
        if not sub:
            return False

        # 2. Update Destination Message Embed
        dest_msg_id = sub.get("dest_message_id")
        dest_ch_id = form.get("dest_channel_id")
        if dest_ch_id and dest_msg_id:
            ch = await self._resolve_guild_channel(guild, dest_ch_id)
            if ch and hasattr(ch, "fetch_message"):
                try:
                    msg = await ch.fetch_message(dest_msg_id)
                    if msg.embeds:
                        embed = msg.embeds[0]
                        embed.color = 0xEF4444  # Red
                        for i, f in enumerate(embed.fields):
                            if f.name.lower() == "status":
                                embed.set_field_at(i, name="Status", value=f"**❌ Rejected by {reviewer_name}**", inline=True)
                        embed.add_field(name="Rejection Reason", value=reason[:1000], inline=False)
                        new_view = build_review_view(sub_id, disabled=True)
                        await msg.edit(embed=embed, view=new_view)
                except Exception as e:
                    logger.warning("Could not update destination embed #%s: %s", dest_msg_id, e)

        # 3. DM Submitter
        try:
            submitter = await self.bot.fetch_user(sub["user_id"])
            if submitter:
                dm_text = f"❌ Your submission for **{form['title']}** in **{guild.name}** was **Rejected**.\n**Reason:** {reason}"
                await submitter.send(dm_text)
        except Exception:
            pass

        await self._send_interaction_reply(interaction, f"❌ Submission **#{sub_id}** has been rejected.")
        return True

    async def process_staff_dm(
        self,
        interaction: Optional[discord.Interaction],
        sub_id: int,
        form: Dict[str, Any],
        dm_message: str,
        reviewer_user: Optional[discord.User | discord.Member] = None
    ) -> bool:
        """Sends an official staff message to the submitter and notes it on the destination message."""
        if interaction is not None and not interaction.response.is_done():
            await interaction.response.defer(ephemeral=True)

        reviewer = reviewer_user or (interaction.user if interaction else None)
        reviewer_name = getattr(reviewer, "name", "Staff Reviewer")
        reviewer_mention = getattr(reviewer, "mention", reviewer_name)
        guild = (interaction.guild if interaction else None) or self.bot.get_guild(form["guild_id"])
        sub = await self.db.get_submission(sub_id)
        if not sub or not guild:
            await self._send_interaction_reply(interaction, "❌ Submission or server context unavailable.")
            return False

        dm_delivered = False
        try:
            submitter = await self.bot.fetch_user(sub["user_id"])
            if submitter:
                embed = discord.Embed(
                    title=f"💬 Staff Message regarding '{form['title']}'",
                    description=dm_message,
                    color=0x6366F1,
                    timestamp=datetime.now(timezone.utc)
                )
                embed.set_footer(text=f"Server: {guild.name} • Sent by {reviewer_name}")
                await submitter.send(embed=embed)
                dm_delivered = True
        except Exception as e:
            logger.warning("Could not DM user %s: %s", sub["user_id"], e)

        # Log on destination channel
        dest_ch_id = form.get("dest_channel_id")
        if dest_ch_id:
            ch = await self._resolve_guild_channel(guild, dest_ch_id)
            if ch and hasattr(ch, "send"):
                try:
                    await ch.send(
                        content=f"💬 Staff {reviewer_mention} sent a DM to submitter <@{sub['user_id']}> regarding submission **#{sub_id}**:\n> {dm_message[:200]}",
                        allowed_mentions=discord.AllowedMentions.none()
                    )
                except Exception:
                    pass

        if dm_delivered:
            resp_text = f"✅ Staff DM sent to <@{sub['user_id']}> successfully."
        else:
            resp_text = "⚠️ Could not deliver DM to user (they may have DMs closed), but message was logged to destination channel."
        await self._send_interaction_reply(interaction, resp_text)
        return dm_delivered

    # =========================================================================
    # Discord Slash Commands (/form ...)
    # =========================================================================

    @form_group.command(name="create", description="Create a new custom form")
    @app_commands.describe(
        title="Title of the form (e.g., Staff Application)",
        dest_channel="Channel where new submissions will be delivered",
        description="Optional description or instructions for the form",
        review_enabled="Require staff approval/rejection for submissions",
        approved_role="Role to grant automatically upon approval (optional)",
        max_submissions="Max submissions per user (0 for unlimited)",
        cooldown="Cooldown between submissions in seconds (default: 60)",
        allow_edit="Allow users to re-edit their submissions before review (default: True)"
    )
    @app_commands.checks.has_permissions(manage_guild=True)
    async def cmd_create_form(
        self,
        interaction: discord.Interaction,
        title: str,
        dest_channel: discord.TextChannel,
        description: Optional[str] = None,
        review_enabled: bool = False,
        approved_role: Optional[discord.Role] = None,
        max_submissions: int = 0,
        cooldown: int = 60,
        allow_edit: bool = True,
    ):
        guild = interaction.guild
        if not guild:
            return

        # Role Hierarchy Security Check
        if approved_role:
            bot_top = guild.me.top_role
            user_top = interaction.user.top_role if isinstance(interaction.user, discord.Member) else None
            if (user_top and approved_role.position >= user_top.position) or (approved_role.position >= bot_top.position):
                await interaction.response.send_message(
                    "❌ **Role Hierarchy Error:** The approved role must be strictly lower than both your highest role and the bot's highest role.",
                    ephemeral=True
                )
                return
            if approved_role.permissions.administrator or approved_role.permissions.manage_guild:
                await interaction.response.send_message(
                    "❌ **Security Violation:** The approved role cannot possess Administrator or Manage Server permissions.",
                    ephemeral=True
                )
                return

        form_id = await self.db.create_form(
            guild_id=guild.id,
            title=title,
            dest_channel_id=dest_channel.id,
            description=description,
            review_enabled=review_enabled,
            approved_role_id=approved_role.id if approved_role else None,
            max_submissions_per_user=max_submissions,
            cooldown_seconds=cooldown,
            allow_edit=allow_edit,
            created_by=f"{interaction.user.name} ({interaction.user.id})"
        )

        embed = discord.Embed(
            title="✅ Form Created Successfully",
            description=f"**Form ID:** `{form_id}`\n**Title:** {title}\n**Destination:** {dest_channel.mention}\n**Review Required:** {'Yes' if review_enabled else 'No'}",
            color=0x10B981
        )
        embed.add_field(name="Next Steps", value=f"• Add questions: `/form question add form_id:{form_id} ...`\n• Publish embed: `/form publish form_id:{form_id}`\n• Or configure in Web Dashboard!", inline=False)
        await interaction.response.send_message(embed=embed, ephemeral=True)

    @form_group.command(name="list", description="List all forms created on this server")
    @app_commands.checks.has_permissions(manage_guild=True)
    async def cmd_list_forms(self, interaction: discord.Interaction):
        forms = await self.db.list_forms(interaction.guild_id)  # type: ignore
        if not forms:
            await interaction.response.send_message("ℹ️ No forms have been created on this server yet. Create one with `/form create`.", ephemeral=True)
            return

        fields = []
        for f in forms:
            status_emoji = "🔴 Closed" if (f.get("is_closed") or not f.get("is_enabled")) else "🟢 Open"
            fields.append((
                f"#{f['id']}: {f['title']}",
                f"• Status: {status_emoji}\n• Questions: **{f.get('question_count', 0)}**\n• Submissions: **{f.get('total_submissions', 0)}**\n• Review: {'Enabled' if f.get('review_enabled') else 'Disabled'}",
                True
            ))
        embeds = build_paginated_embeds(
            title=f"📋 Server Forms ({len(forms)})",
            continued_title="📋 Server Forms (Continued)",
            color=0x6366F1,
            fields=fields
        )
        await interaction.response.send_message(embeds=embeds[:10], ephemeral=True)

    @form_group.command(name="publish", description="Publish the public interactive form panel to a channel")
    @app_commands.describe(
        form_id="ID of the form to publish",
        channel="Channel to publish the form embed to (defaults to current channel)"
    )
    @app_commands.checks.has_permissions(manage_guild=True)
    async def cmd_publish_form(self, interaction: discord.Interaction, form_id: int, channel: Optional[discord.TextChannel] = None):
        if interaction is not None and not interaction.response.is_done():
            await interaction.response.defer(ephemeral=True)

        target_ch = channel or interaction.channel
        if not isinstance(target_ch, discord.TextChannel):
            await interaction.followup.send("❌ Target channel must be a text channel.", ephemeral=True)
            return

        form = await self.db.get_form(interaction.guild_id, form_id)  # type: ignore
        if not form:
            await interaction.followup.send("❌ Form not found on this server.", ephemeral=True)
            return

        result = await self.move_or_publish_panel(
            form=form,
            target_channel_id=target_ch.id,
            old_channel_id=form.get("panel_channel_id"),
            old_message_id=form.get("panel_message_id"),
        )
        if not result.get("success"):
            await interaction.followup.send(f"⚠️ {result.get('error', 'Failed to publish panel.')}", ephemeral=True)
            return

        jump_url = result.get("jump_url", "")
        jump_part = f" [Jump to Panel]({jump_url})" if jump_url else ""
        await interaction.followup.send(
            f"✅ Form **#{form_id}** panel has been published to {target_ch.mention}!{jump_part}",
            ephemeral=True
        )

    @form_group.command(name="schedule", description="Configure open and close schedule for a form")
    @app_commands.describe(
        form_id="ID of the form to schedule",
        duration="Relative duration from now (e.g., '5h', '30m', '2d')",
        opens_at="Manual Unix timestamp when form should open (optional)",
        closes_at="Manual Unix timestamp when form should close (optional)"
    )
    @app_commands.checks.has_permissions(manage_guild=True)
    async def cmd_schedule_form(
        self,
        interaction: discord.Interaction,
        form_id: int,
        duration: Optional[str] = None,
        opens_at: Optional[int] = None,
        closes_at: Optional[int] = None
    ):
        form = await self.db.get_form(interaction.guild_id, form_id)  # type: ignore
        if not form:
            await interaction.response.send_message("❌ Form not found.", ephemeral=True)
            return

        now = int(time.time())
        target_open = opens_at
        target_close = closes_at

        if duration:
            sec = parse_relative_duration(duration)
            if not sec:
                await interaction.response.send_message("❌ Invalid duration format. Examples: `30m`, `5h`, `2d`, `1w`.", ephemeral=True)
                return
            target_open = now
            target_close = now + sec

        await self.db.update_form(
            interaction.guild_id,  # type: ignore
            form_id,
            opens_at=target_open,
            closes_at=target_close,
            is_closed=False,
            closed_report_sent=False
        )
        self.invalidate_cache(form_id)
        form["opens_at"] = target_open
        form["closes_at"] = target_close
        form["is_closed"] = 0
        form["closed_report_sent"] = 0

        await self.refresh_panel_message(form)

        info = f"✅ Form **#{form_id}** schedule updated!"
        if target_open:
            info += f"\n• **Opens:** <t:{target_open}:R> (<t:{target_open}:F>)"
        if target_close:
            info += f"\n• **Closes:** <t:{target_close}:R> (<t:{target_close}:F>)"
        await interaction.response.send_message(info, ephemeral=True)

    @form_group.command(name="close", description="Manually close an open form")
    @app_commands.describe(form_id="ID of the form to close")
    @app_commands.checks.has_permissions(manage_guild=True)
    async def cmd_close_form(self, interaction: discord.Interaction, form_id: int):
        form = await self.db.get_form(interaction.guild_id, form_id)  # type: ignore
        if not form:
            await interaction.response.send_message("❌ Form not found.", ephemeral=True)
            return

        await self.db.set_form_closed(interaction.guild_id, form_id, is_closed=True)  # type: ignore
        self.invalidate_cache(form_id)
        form["is_closed"] = 1
        await self.refresh_panel_message(form)
        await interaction.response.send_message(f"🔒 Form **#{form_id}** is now closed.", ephemeral=True)

    @form_group.command(name="reopen", description="Reopen a closed form")
    @app_commands.describe(form_id="ID of the form to reopen")
    @app_commands.checks.has_permissions(manage_guild=True)
    async def cmd_reopen_form(self, interaction: discord.Interaction, form_id: int):
        form = await self.db.get_form(interaction.guild_id, form_id)  # type: ignore
        if not form:
            await interaction.response.send_message("❌ Form not found.", ephemeral=True)
            return

        await self.db.update_form(interaction.guild_id, form_id, is_closed=False, closes_at=None, closed_report_sent=False)  # type: ignore
        self.invalidate_cache(form_id)
        form["is_closed"] = 0
        form["closes_at"] = None
        form["closed_report_sent"] = 0
        await self.refresh_panel_message(form)
        await interaction.response.send_message(f"🟢 Form **#{form_id}** has been reopened.", ephemeral=True)

    @form_group.command(name="export", description="Export form submissions to Excel (.xlsx) or CSV")
    @app_commands.describe(
        form_id="ID of the form to export",
        format="Export format: 'csv' or 'xlsx'",
        status="Filter submissions by status: all, pending, approved, rejected"
    )
    @app_commands.choices(
        format=[
            app_commands.Choice(name="CSV Spreadsheet (.csv)", value="csv"),
            app_commands.Choice(name="Microsoft Excel (.xlsx)", value="xlsx")
        ],
        status=[
            app_commands.Choice(name="All Submissions", value="all"),
            app_commands.Choice(name="Pending Review", value="pending"),
            app_commands.Choice(name="Approved Only", value="approved"),
            app_commands.Choice(name="Rejected Only", value="rejected")
        ]
    )
    @app_commands.checks.has_permissions(manage_guild=True)
    async def cmd_export_form(
        self,
        interaction: discord.Interaction,
        form_id: int,
        format: str = "csv",
        status: str = "all"
    ):
        await interaction.response.defer(ephemeral=True)
        form = await self.db.get_form(interaction.guild_id, form_id)  # type: ignore
        if not form:
            await interaction.followup.send("❌ Form not found.", ephemeral=True)
            return

        questions = await self.db.get_questions(form_id)
        submissions = await self.db.list_submissions(interaction.guild_id, form_id, status=status, limit=5000)  # type: ignore

        if format == "xlsx" and OPENPYXL_AVAILABLE:
            file_bytes = await asyncio.to_thread(generate_xlsx_bytes, form, questions, submissions)
            file_name = f"form_{form_id}_submissions.xlsx"
        else:
            file_bytes = await asyncio.to_thread(generate_csv_bytes, form, questions, submissions)
            file_name = f"form_{form_id}_submissions.csv"

        discord_file = discord.File(fp=file_bytes, filename=file_name)
        await interaction.followup.send(
            f"📊 Exported **{len(submissions)}** submissions for **{form['title']}** ({status.upper()}):",
            file=discord_file,
            ephemeral=True
        )

    # =========================================================================
    # Question Management Subcommands (/form question ...)
    # =========================================================================

    @question_group.command(name="add", description="Add a new custom question to a form")
    @app_commands.describe(
        form_id="ID of the target form",
        label="Question text or prompt (max 45 chars)",
        style="Input style: short single-line or paragraph multi-line",
        placeholder="Optional hint text displayed in the input (max 100 chars)",
        required="Whether an answer is mandatory",
        min_length="Minimum character length (0 to 1000)",
        max_length="Maximum character length (up to 1000)",
        is_unique="Require unique value across submissions (blocks duplicate entries)"
    )
    @app_commands.choices(style=[
        app_commands.Choice(name="Short Single-Line", value="short"),
        app_commands.Choice(name="Paragraph Multi-Line", value="paragraph")
    ])
    @app_commands.checks.has_permissions(manage_guild=True)
    async def cmd_add_question(
        self,
        interaction: discord.Interaction,
        form_id: int,
        label: str,
        style: str = "short",
        placeholder: Optional[str] = None,
        required: bool = True,
        min_length: int = 0,
        max_length: int = 1000,
        is_unique: bool = False,
    ):
        form = await self.db.get_form(interaction.guild_id, form_id)  # type: ignore
        if not form:
            await interaction.response.send_message("❌ Form not found.", ephemeral=True)
            return

        qid = await self.db.add_question(
            form_id=form_id,
            label=label,
            style=style,
            placeholder=placeholder,
            required=required,
            min_length=min_length,
            max_length=max_length,
            is_unique=is_unique,
        )
        self.invalidate_cache(form_id)

        all_q = await self.db.get_questions(form_id)
        unique_line = "\n• Unique Field: **🔒 Yes (Duplicates Blocked)**" if is_unique else ""
        await interaction.response.send_message(
            f"✅ Question **#{qid}** added to Form **#{form_id}**!\n"
            f"• Label: **{label[:45]}**\n"
            f"• Style: **{style.capitalize()}**{unique_line}\n"
            f"• Total Questions: **{len(all_q)}** (Forms with 6+ questions will automatically use chained multi-page modals).",
            ephemeral=True
        )

    @question_group.command(name="list", description="List all questions for a form")
    @app_commands.describe(form_id="ID of the target form")
    @app_commands.checks.has_permissions(manage_guild=True)
    async def cmd_list_questions(self, interaction: discord.Interaction, form_id: int):
        form = await self.db.get_form(interaction.guild_id, form_id)  # type: ignore
        if not form:
            await interaction.response.send_message("❌ Form not found.", ephemeral=True)
            return

        questions = await self.db.get_questions(form_id)
        if not questions:
            await interaction.response.send_message(f"ℹ️ Form **#{form_id}** currently has no questions.", ephemeral=True)
            return

        fields = []
        for idx, q in enumerate(questions, start=1):
            req = "Required" if q.get("required") else "Optional"
            uniq = " | 🔒 Unique" if q.get("is_unique") else ""
            fields.append((
                f"#{idx} (ID: {q['id']}): {q['label']}",
                f"• Style: {q.get('style', 'short').capitalize()} | {req}{uniq}\n• Limits: {q.get('min_length', 0)}-{q.get('max_length', 1000)} chars\n• Placeholder: `{q.get('placeholder') or 'None'}`",
                False
            ))
        embeds = build_paginated_embeds(
            title=f"❓ Questions for Form #{form_id}: {form['title']}",
            continued_title=f"❓ Questions for Form #{form_id} (Continued)",
            description=f"Total: **{len(questions)}** questions",
            color=0x6366F1,
            fields=fields
        )
        await interaction.response.send_message(embeds=embeds[:10], ephemeral=True)

    @question_group.command(name="delete", description="Delete a question from a form")
    @app_commands.describe(form_id="ID of the form", question_id="ID of the question to delete")
    @app_commands.checks.has_permissions(manage_guild=True)
    async def cmd_delete_question(self, interaction: discord.Interaction, form_id: int, question_id: int):
        form = await self.db.get_form(interaction.guild_id, form_id)  # type: ignore
        if not form:
            await interaction.response.send_message("❌ Form not found.", ephemeral=True)
            return

        success = await self.db.delete_question(form_id, question_id)
        if success:
            self.invalidate_cache(form_id)
            await interaction.response.send_message(f"🗑️ Question **#{question_id}** deleted from Form **#{form_id}**.", ephemeral=True)
        else:
            await interaction.response.send_message("❌ Question not found on this form.", ephemeral=True)


async def setup(bot: commands.Bot):
    await bot.add_cog(FormsCog(bot))
