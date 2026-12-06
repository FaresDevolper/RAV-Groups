"""
group_control.py - لوحة تحكم مسؤولي القروبات (ملف إضافي بجانب main.py)

يضيف:
  - لوحة أزرار لمسؤولي القروبات فقط (كل قروب له مسؤول واحد يحدده الأدمن)
  - تغيير الاسم / إضافة عضو / تغيير اللون / تغيير الإيموجي / سحب رول القروب
  - حد الأعضاء: يبدأ 5 ويزيد +1 كل ما القروب يجيب توب ون يومي (2 ثم 4 ثم 6 ... مرات) وأقصاه 10
  - منع العضو من دخول قروبين (من اللوحة ومن إعطاء الرول يدويا)
  - لوق لكل العمليات
"""

import asyncio
import re
import traceback
from typing import Optional

import discord

BASE_LIMIT = 5
MAX_LIMIT = 10
EMBED_COLOR = 0x7B61FF

H: dict = {}            # دوال مساعدة تمررها main.py في setup()
_locks: dict = {}       # قفل لكل قروب عشان ما يتجاوز الحد لو ضغطوا مرتين بنفس اللحظة

CONTROL_SCHEMA = """
CREATE TABLE IF NOT EXISTS group_managers (
    guild_id INTEGER NOT NULL,
    role_id  INTEGER NOT NULL,
    user_id  INTEGER NOT NULL,
    PRIMARY KEY (guild_id, role_id)
);
CREATE TABLE IF NOT EXISTS group_extra (
    guild_id   INTEGER NOT NULL,
    role_id    INTEGER NOT NULL,
    color      INTEGER,
    emoji      TEXT,
    daily_wins INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (guild_id, role_id)
);
CREATE TABLE IF NOT EXISTS control_settings (
    guild_id      INTEGER PRIMARY KEY,
    panel_channel INTEGER,
    panel_message INTEGER,
    log_channel   INTEGER
);
CREATE TABLE IF NOT EXISTS control_log (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    guild_id  INTEGER NOT NULL,
    at        TEXT NOT NULL,
    action    TEXT NOT NULL,
    role_id   INTEGER,
    actor_id  INTEGER,
    target_id INTEGER,
    old_value TEXT,
    new_value TEXT,
    note      TEXT
);
"""


def diag(text: str):
    fn = H.get("diag")
    if fn:
        fn(text)
    else:
        print(f"[تشخيص] {text}", flush=True)


def why(error: BaseException) -> str:
    fn = H.get("explain")
    return fn(error) if fn else f"{type(error).__name__} : {error}"


# ============================== قاعدة البيانات ==============================
async def init_db(db):
    await db.conn.executescript(CONTROL_SCHEMA)
    await db.conn.commit()


async def manager_of_user(db, guild_id, user_id) -> Optional[int]:
    rows = await db._all(
        "SELECT role_id FROM group_managers WHERE guild_id=? AND user_id=?", (guild_id, user_id)
    )
    return rows[0][0] if rows else None


async def manager_of_group(db, guild_id, role_id) -> Optional[int]:
    rows = await db._all(
        "SELECT user_id FROM group_managers WHERE guild_id=? AND role_id=?", (guild_id, role_id)
    )
    return rows[0][0] if rows else None


async def set_manager(db, guild_id, role_id, user_id):
    await db._run(
        """INSERT INTO group_managers (guild_id, role_id, user_id) VALUES (?, ?, ?)
           ON CONFLICT(guild_id, role_id) DO UPDATE SET user_id = excluded.user_id""",
        (guild_id, role_id, user_id),
    )


async def clear_manager(db, guild_id, role_id) -> bool:
    n = await db._run("DELETE FROM group_managers WHERE guild_id=? AND role_id=?", (guild_id, role_id))
    return n > 0


async def list_managers(db, guild_id):
    return await db._all(
        "SELECT role_id, user_id FROM group_managers WHERE guild_id=?", (guild_id,)
    )


async def get_extras(db, guild_id) -> dict:
    rows = await db._all("SELECT role_id, color, emoji FROM group_extra WHERE guild_id=?", (guild_id,))
    return {r[0]: (r[1], r[2]) for r in rows}


def card_extras(extras: dict, role_id: int) -> dict:
    """بيانات اللون والإيموجي اللي تنضاف لبطاقة التوب"""
    color, emoji = extras.get(role_id, (None, None))
    rgb = ((color >> 16) & 255, (color >> 8) & 255, color & 255) if color is not None else None
    return {"color": rgb, "emoji": emoji}


async def save_color(db, guild_id, role_id, color: int):
    await db._run(
        """INSERT INTO group_extra (guild_id, role_id, color) VALUES (?, ?, ?)
           ON CONFLICT(guild_id, role_id) DO UPDATE SET color = excluded.color""",
        (guild_id, role_id, color),
    )


async def save_emoji(db, guild_id, role_id, emoji: str):
    await db._run(
        """INSERT INTO group_extra (guild_id, role_id, emoji) VALUES (?, ?, ?)
           ON CONFLICT(guild_id, role_id) DO UPDATE SET emoji = excluded.emoji""",
        (guild_id, role_id, emoji),
    )


async def get_wins(db, guild_id, role_id) -> int:
    rows = await db._all(
        "SELECT daily_wins FROM group_extra WHERE guild_id=? AND role_id=?", (guild_id, role_id)
    )
    return int(rows[0][0]) if rows else 0


async def add_win(db, guild_id, role_id) -> int:
    await db._run(
        """INSERT INTO group_extra (guild_id, role_id, daily_wins) VALUES (?, ?, 1)
           ON CONFLICT(guild_id, role_id) DO UPDATE SET daily_wins = daily_wins + 1""",
        (guild_id, role_id),
    )
    return await get_wins(db, guild_id, role_id)


async def get_settings(db, guild_id) -> dict:
    rows = await db._all(
        "SELECT panel_channel, panel_message, log_channel FROM control_settings WHERE guild_id=?",
        (guild_id,),
    )
    if not rows:
        return {"panel_channel": None, "panel_message": None, "log_channel": None}
    r = rows[0]
    return {"panel_channel": r[0], "panel_message": r[1], "log_channel": r[2]}


async def save_panel(db, guild_id, channel_id, message_id):
    await db._run(
        """INSERT INTO control_settings (guild_id, panel_channel, panel_message) VALUES (?, ?, ?)
           ON CONFLICT(guild_id) DO UPDATE SET
               panel_channel = excluded.panel_channel,
               panel_message = excluded.panel_message""",
        (guild_id, channel_id, message_id),
    )


async def save_log_channel(db, guild_id, channel_id):
    await db._run(
        """INSERT INTO control_settings (guild_id, log_channel) VALUES (?, ?)
           ON CONFLICT(guild_id) DO UPDATE SET log_channel = excluded.log_channel""",
        (guild_id, channel_id),
    )


# ============================== حد الأعضاء ==============================
def bonus_from_wins(wins: int) -> int:
    """أول زيادة بعد 2 توب ون، الثانية بعد 4 إضافية، الثالثة بعد 6 إضافية ... (أقصى زيادة حتى MAX_LIMIT)"""
    bonus, need, left = 0, 2, wins
    while bonus < MAX_LIMIT - BASE_LIMIT and left >= need:
        left -= need
        bonus += 1
        need += 2
    return bonus


def limit_from_wins(wins: int) -> int:
    return BASE_LIMIT + bonus_from_wins(wins)


def group_count(role: discord.Role) -> int:
    return len([m for m in role.members if not m.bot])


async def group_limit(bot, guild_id, role_id) -> int:
    return limit_from_wins(await get_wins(bot.db, guild_id, role_id))


# ============================== اللوق ==============================
async def log_action(bot, guild, action, role_id=None, actor=None, target=None,
                     old=None, new=None, note=None):
    """يسجل العملية في القاعدة وفي روم اللوق"""
    actor_id = getattr(actor, "id", actor)
    target_id = getattr(target, "id", target)
    try:
        await bot.db._run(
            """INSERT INTO control_log (guild_id, at, action, role_id, actor_id, target_id,
                                        old_value, new_value, note)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (guild.id, discord.utils.utcnow().isoformat(), action, role_id, actor_id, target_id,
             None if old is None else str(old), None if new is None else str(new), note),
        )
    except Exception as e:
        diag(f"فشل تسجيل اللوق في القاعدة | السبب : {why(e)}")

    try:
        settings = await get_settings(bot.db, guild.id)
        channel = guild.get_channel(settings["log_channel"]) if settings["log_channel"] else None
        if channel is None:
            return
        embed = discord.Embed(title=action, color=EMBED_COLOR, timestamp=discord.utils.utcnow())
        if role_id:
            embed.add_field(name="القروب", value=f"<@&{role_id}>", inline=True)
        embed.add_field(name="بواسطة", value=f"<@{actor_id}>" if actor_id else "البوت (تلقائي)", inline=True)
        if target_id:
            embed.add_field(name="العضو", value=f"<@{target_id}>", inline=True)
        if old is not None:
            embed.add_field(name="من", value=str(old)[:1000], inline=True)
        if new is not None:
            embed.add_field(name="إلى", value=str(new)[:1000], inline=True)
        if note:
            embed.add_field(name="ملاحظة", value=str(note)[:1000], inline=False)
        await channel.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())
    except Exception as e:
        diag(f"فشل إرسال اللوق للروم | السبب : {why(e)}")


# ============================== التحقق من المسؤول ==============================
async def deny(interaction: discord.Interaction, text: str):
    if interaction.response.is_done():
        await interaction.followup.send(text, ephemeral=True)
    else:
        await interaction.response.send_message(text, ephemeral=True)


async def resolve_manager(interaction: discord.Interaction) -> Optional[discord.Role]:
    """يرجع رول القروب اللي يديره الضاغط، وإلا يرفضه ويرجع None"""
    guild = interaction.guild
    if guild is None:
        return None
    bot = interaction.client
    role_id = await manager_of_user(bot.db, guild.id, interaction.user.id)
    if role_id is None:
        await deny(interaction, "هذي اللوحة لمسؤولي القروبات فقط ❌")
        return None
    groups = await bot.get_groups(guild.id)
    role = guild.get_role(role_id)
    if role_id not in groups or role is None:
        await deny(interaction, "قروبك غير مسجل أو الرول انحذف ، كلم الإدارة")
        return None
    return role


async def ui_error(interaction: discord.Interaction, error: Exception):
    diag(f"فشل في لوحة التحكم | السبب : {why(error)}")
    traceback.print_exception(type(error), error, error.__traceback__)
    try:
        await deny(interaction, "صار خطأ ، حاول مرة ثانية")
    except discord.HTTPException:
        pass


def valid_emoji(text: str) -> bool:
    t = text.strip()
    if not t or len(t) > 12:
        return False
    return not re.search(r"[A-Za-z0-9\u0600-\u06FF\s<>:@#]", t)


# ============================== العمليات ==============================
async def add_member_to_group(bot, guild, role, actor, target) -> str:
    groups = await bot.get_groups(guild.id)
    lock = _locks.setdefault((guild.id, role.id), asyncio.Lock())
    async with lock:
        limit = await group_limit(bot, guild.id, role.id)
        count = group_count(role)

        if target.bot:
            return "❌ ما تقدر تضيف بوت للقروب"
        if role in target.roles:
            return f"❌ {target.mention} موجود في قروبك أصلا"

        others = [r for r in target.roles if r.id in groups and r.id != role.id]
        if others:
            other_name = groups[others[0].id]
            await log_action(bot, guild, "رفض إضافة عضو (موجود بقروب ثاني)", role.id, actor, target,
                             note=f"العضو موجود في قروب {other_name}")
            return f"❌ {target.mention} موجود في قروب {other_name} ، ممنوع العضو يكون في قروبين"

        if count >= limit:
            await log_action(bot, guild, "رفض إضافة عضو (وصل الحد)", role.id, actor, target,
                             note=f"الحد {limit} والأعضاء {count}")
            return f"❌ حد القروب {limit} وأنت معطي {count}"

        try:
            await target.add_roles(role, reason=f"إضافة عضو للقروب بواسطة {actor} (لوحة التحكم)")
        except discord.Forbidden:
            return "❌ ما قدرت أعطيه الرول ، لازم رول البوت يكون فوق رول القروب وعنده صلاحية Manage Roles"
        except discord.HTTPException as e:
            return f"❌ فشلت الإضافة : {why(e)}"
        await asyncio.sleep(0.7)

    await log_action(bot, guild, "إضافة عضو للقروب", role.id, actor, target,
                     old=f"{count}/{limit}", new=f"{count + 1}/{limit}")
    return f"✅ تمت إضافة {target.mention} للقروب ({count + 1}/{limit})"


async def remove_member_from_group(bot, guild, role, actor, target) -> str:
    if role not in target.roles:
        return f"❌ {target.mention} ما عنده رول قروبك"
    limit = await group_limit(bot, guild.id, role.id)
    count = group_count(role)
    try:
        await target.remove_roles(role, reason=f"سحب رول القروب بواسطة {actor} (لوحة التحكم)")
    except discord.Forbidden:
        return "❌ ما قدرت أسحب الرول ، لازم رول البوت يكون فوق رول القروب وعنده صلاحية Manage Roles"
    except discord.HTTPException as e:
        return f"❌ فشل السحب : {why(e)}"
    await log_action(bot, guild, "سحب رول القروب من عضو", role.id, actor, target,
                     old=f"{count}/{limit}", new=f"{count - 1}/{limit}")
    return f"✅ تم سحب رول القروب من {target.mention} ({count - 1}/{limit})"


async def on_daily_win(bot, guild, role_id: int):
    """تستدعيها main.py لما قروب يفوز بتوب ون يومي (إعلان رسمي)"""
    try:
        wins = await add_win(bot.db, guild.id, role_id)
        old_limit = limit_from_wins(wins - 1)
        new_limit = limit_from_wins(wins)
        groups = await bot.get_groups(guild.id)
        name = groups.get(role_id, "القروب")
        await log_action(bot, guild, "توب ون يومي", role_id, None,
                         note=f"إجمالي مرات التوب ون اليومي {wins}")
        if new_limit <= old_limit:
            return
        manager_id = await manager_of_group(bot.db, guild.id, role_id)
        note = "ما فيه مسؤول للقروب"
        if manager_id:
            try:
                user = guild.get_member(manager_id) or await bot.fetch_user(manager_id)
                await user.send(
                    f"🎉 عشان قروبك **{name}** جاب توب ون لليومي ({wins} مرات بالمجموع) "
                    f"زاد عندك الحد +1 وصار حد القروب **{new_limit}** أعضاء"
                )
                note = "وصلت رسالة الخاص للمسؤول"
            except discord.HTTPException as e:
                note = f"ما وصلت رسالة الخاص للمسؤول : {why(e)}"
        await log_action(bot, guild, "زيادة حد القروب (تلقائي)", role_id, None, manager_id,
                         old=old_limit, new=new_limit, note=note)
    except Exception as e:
        diag(f"فشل احتساب التوب ون اليومي للقروب {role_id} | السبب : {why(e)}")


# ============================== النوافذ والأزرار ==============================
class RenameModal(discord.ui.Modal, title="تغيير اسم القروب"):
    new_name = discord.ui.TextInput(label="الاسم الجديد", min_length=1, max_length=30)

    def __init__(self, role_id: int, old: str):
        super().__init__()
        self.role_id = role_id
        self.old = old
        self.new_name.default = old

    async def on_submit(self, interaction: discord.Interaction):
        role = await resolve_manager(interaction)
        if role is None:
            return
        if role.id != self.role_id:
            await deny(interaction, "ما تقدر تعدل قروب غير قروبك ❌")
            return
        name = self.new_name.value.strip()[:30]
        if not name:
            await deny(interaction, "الاسم فاضي ❌")
            return
        bot = interaction.client
        await bot.db.rename_group(interaction.guild.id, role.id, name)
        bot.invalidate(interaction.guild.id)
        await interaction.response.send_message("تم تغيير الاسم ✅", ephemeral=True)
        await log_action(bot, interaction.guild, "تغيير اسم القروب", role.id, interaction.user,
                         old=self.old, new=name)

    async def on_error(self, interaction: discord.Interaction, error: Exception):
        await ui_error(interaction, error)


class ColorModal(discord.ui.Modal, title="تغيير لون القروب"):
    value = discord.ui.TextInput(label="كود اللون (مثال #8c87ca)", min_length=6, max_length=7)

    def __init__(self, role_id: int, old: str):
        super().__init__()
        self.role_id = role_id
        self.old = old
        self.value.default = old

    async def on_submit(self, interaction: discord.Interaction):
        role = await resolve_manager(interaction)
        if role is None:
            return
        if role.id != self.role_id:
            await deny(interaction, "ما تقدر تعدل قروب غير قروبك ❌")
            return
        raw = self.value.value.strip().lstrip("#")
        if not re.fullmatch(r"[0-9a-fA-F]{6}", raw):
            await deny(interaction, "اللون لازم كود هيكس من 6 خانات مثل #8c87ca ❌")
            return
        color = int(raw, 16)
        bot = interaction.client
        await interaction.response.defer(ephemeral=True)
        role_note = ""
        try:
            await role.edit(colour=discord.Colour(color), reason=f"تغيير لون القروب بواسطة {interaction.user}")
        except discord.HTTPException as e:
            role_note = "\n⚠️ ما قدرت أغير لون الرول نفسه (لازم رول البوت فوق رول القروب) ، تغير على بطاقة التوب فقط"
            diag(f"فشل تغيير لون الرول | السبب : {why(e)}")
        await save_color(bot.db, interaction.guild.id, role.id, color)
        bot.render_cache.clear()
        await interaction.followup.send(f"تم تغيير اللون إلى #{raw.lower()} ✅{role_note}", ephemeral=True)
        await log_action(bot, interaction.guild, "تغيير لون القروب", role.id, interaction.user,
                         old=self.old, new=f"#{raw.lower()}", note=role_note.strip() or None)

    async def on_error(self, interaction: discord.Interaction, error: Exception):
        await ui_error(interaction, error)


class EmojiModal(discord.ui.Modal, title="تغيير إيموجي القروب"):
    value = discord.ui.TextInput(label="الإيموجي (إيموجي عادي واحد)", min_length=1, max_length=12)

    def __init__(self, role_id: int, old: str):
        super().__init__()
        self.role_id = role_id
        self.old = old
        if old and old != "بدون":
            self.value.default = old

    async def on_submit(self, interaction: discord.Interaction):
        role = await resolve_manager(interaction)
        if role is None:
            return
        if role.id != self.role_id:
            await deny(interaction, "ما تقدر تعدل قروب غير قروبك ❌")
            return
        emoji = self.value.value.strip()
        if not valid_emoji(emoji):
            await deny(interaction, "اكتب إيموجي عادي فقط (مو نص ولا إيموجي سيرفر) ❌")
            return
        bot = interaction.client
        await interaction.response.defer(ephemeral=True)
        role_note = ""
        try:
            await role.edit(display_icon=emoji, reason=f"تغيير إيموجي القروب بواسطة {interaction.user}")
        except discord.HTTPException as e:
            role_note = "\n⚠️ الرول نفسه ما انحط عليه الإيموجي (السيرفر يحتاج ميزة أيقونات الرول) ، تغير على بطاقة التوب فقط"
            diag(f"فشل تغيير إيموجي الرول | السبب : {why(e)}")
        await save_emoji(bot.db, interaction.guild.id, role.id, emoji)
        bot.render_cache.clear()
        await interaction.followup.send(f"تم تغيير الإيموجي إلى {emoji} ✅{role_note}", ephemeral=True)
        await log_action(bot, interaction.guild, "تغيير إيموجي القروب", role.id, interaction.user,
                         old=self.old, new=emoji, note=role_note.strip() or None)

    async def on_error(self, interaction: discord.Interaction, error: Exception):
        await ui_error(interaction, error)


class MemberPickView(discord.ui.View):
    """قائمة اختيار العضو (تظهر للمسؤول فقط)"""

    def __init__(self, role_id: int, mode: str):
        super().__init__(timeout=120)
        self.role_id = role_id
        self.mode = mode
        self.select = discord.ui.UserSelect(placeholder="اختر العضو", min_values=1, max_values=1)
        self.select.callback = self.on_pick
        self.add_item(self.select)

    async def on_pick(self, interaction: discord.Interaction):
        role = await resolve_manager(interaction)
        if role is None:
            return
        if role.id != self.role_id:
            await deny(interaction, "ما تقدر تعدل قروب غير قروبك ❌")
            return
        await interaction.response.defer()
        guild = interaction.guild
        picked = self.select.values[0]
        member = guild.get_member(picked.id)
        if member is None:
            try:
                member = await guild.fetch_member(picked.id)
            except discord.HTTPException:
                await interaction.edit_original_response(content="❌ ما لقيت العضو في السيرفر", view=None)
                return
        bot = interaction.client
        if self.mode == "add":
            text = await add_member_to_group(bot, guild, role, interaction.user, member)
        else:
            text = await remove_member_from_group(bot, guild, role, interaction.user, member)
        await interaction.edit_original_response(content=text, view=None)
        self.stop()

    async def on_error(self, interaction: discord.Interaction, error: Exception, item):
        await ui_error(interaction, error)


def panel_embed() -> discord.Embed:
    return discord.Embed(
        title="لوحة تحكم القروبات",
        description="لمسؤولي القروبات فقط",
        color=EMBED_COLOR,
    )


class ControlPanelView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="تغيير اسم القروب", emoji="✏️", style=discord.ButtonStyle.primary,
                       custom_id="cp:rename", row=0)
    async def rename(self, interaction: discord.Interaction, button: discord.ui.Button):
        role = await resolve_manager(interaction)
        if role is None:
            return
        groups = await interaction.client.get_groups(interaction.guild.id)
        await interaction.response.send_modal(RenameModal(role.id, groups.get(role.id, role.name)))

    @discord.ui.button(label="إضافة عضو", emoji="➕", style=discord.ButtonStyle.success,
                       custom_id="cp:add", row=0)
    async def add(self, interaction: discord.Interaction, button: discord.ui.Button):
        role = await resolve_manager(interaction)
        if role is None:
            return
        bot = interaction.client
        limit = await group_limit(bot, interaction.guild.id, role.id)
        count = group_count(role)
        if count >= limit:
            await deny(interaction, f"❌ حد القروب {limit} وأنت معطي {count}")
            return
        await interaction.response.send_message(
            f"اختر العضو اللي تبي تضيفه ({count}/{limit})",
            view=MemberPickView(role.id, "add"), ephemeral=True,
        )

    @discord.ui.button(label="تغيير اللون", emoji="🎨", style=discord.ButtonStyle.secondary,
                       custom_id="cp:color", row=1)
    async def color(self, interaction: discord.Interaction, button: discord.ui.Button):
        role = await resolve_manager(interaction)
        if role is None:
            return
        extras = await get_extras(interaction.client.db, interaction.guild.id)
        current = extras.get(role.id, (None, None))[0]
        if current is None:
            current = role.colour.value
        old = f"#{current:06x}" if current else "#8c87ca"
        await interaction.response.send_modal(ColorModal(role.id, old))

    @discord.ui.button(label="تغيير الإيموجي", emoji="😀", style=discord.ButtonStyle.secondary,
                       custom_id="cp:emoji", row=1)
    async def emoji(self, interaction: discord.Interaction, button: discord.ui.Button):
        role = await resolve_manager(interaction)
        if role is None:
            return
        extras = await get_extras(interaction.client.db, interaction.guild.id)
        old = extras.get(role.id, (None, None))[1] or "بدون"
        await interaction.response.send_modal(EmojiModal(role.id, old))

    @discord.ui.button(label="سحب رول القروب من عضو", emoji="➖", style=discord.ButtonStyle.danger,
                       custom_id="cp:remove", row=2)
    async def remove(self, interaction: discord.Interaction, button: discord.ui.Button):
        role = await resolve_manager(interaction)
        if role is None:
            return
        await interaction.response.send_message(
            "اختر العضو اللي تبي تسحب منه رول القروب",
            view=MemberPickView(role.id, "remove"), ephemeral=True,
        )

    async def on_error(self, interaction: discord.Interaction, error: Exception, item):
        await ui_error(interaction, error)


async def post_panel(bot, guild, channel: discord.TextChannel):
    settings = await get_settings(bot.db, guild.id)
    old_channel = guild.get_channel(settings["panel_channel"]) if settings["panel_channel"] else None
    if old_channel and settings["panel_message"]:
        try:
            old_msg = await old_channel.fetch_message(settings["panel_message"])
            await old_msg.delete()
        except discord.HTTPException:
            pass
    msg = await channel.send(embed=panel_embed(), view=ControlPanelView())
    await save_panel(bot.db, guild.id, channel.id, msg.id)


# ============================== منع القروبين (يدويا) ==============================
async def on_member_update(before: discord.Member, after: discord.Member):
    try:
        bot = H["bot"]
        guild = after.guild
        groups = await bot.get_groups(guild.id)
        if not groups:
            return
        before_ids = {r.id for r in before.roles}
        added = [r for r in after.roles if r.id not in before_ids and r.id in groups]
        if not added:
            return
        added_ids = {r.id for r in added}
        others = [r for r in after.roles if r.id in groups and r.id not in added_ids]
        if others:
            keep, to_remove = others[0], added
        elif len(added) > 1:
            added.sort(key=lambda r: r.position, reverse=True)
            keep, to_remove = added[0], added[1:]
        else:
            return

        actor = None
        try:
            async for entry in guild.audit_logs(limit=6, action=discord.AuditLogAction.member_role_update):
                if entry.target and entry.target.id == after.id and entry.user.id != bot.user.id:
                    actor = entry.user
                    break
        except discord.HTTPException:
            pass

        for role in to_remove:
            try:
                await after.remove_roles(role, reason="ممنوع العضو يكون في قروبين")
            except discord.HTTPException as e:
                diag(f"فشل سحب رول القروب المكرر | السبب : {why(e)}")
                continue
            reason = f"العضو موجود في قروب {groups[keep.id]} ، ممنوع العضو يكون في قروبين"
            await log_action(bot, guild, "رفض إعطاء رول قروب (عضو بقروب ثاني)", role.id, actor, after,
                             note=reason)
            if actor is not None:
                try:
                    await actor.send(f"❌ رفض البوت إعطاء {after.display_name} رول قروب {groups[role.id]} : {reason}")
                except discord.HTTPException:
                    pass
    except Exception as e:
        diag(f"فشل فحص القروبين | السبب : {why(e)}")


# ============================== أوامر الإدارة ==============================
async def c_set_manager(bot, msg, args):
    roles = H["roles_in"](msg.guild, args)
    member = H["first_member"](msg.guild, args)
    if not roles or member is None:
        await H["say"](msg, "مثال: **تعيين مسؤول قروب @الرول @العضو**")
        return
    role = roles[0]
    groups = await bot.get_groups(msg.guild.id)
    if role.id not in groups:
        await H["say"](msg, "هذا الرول غير مسجل كقروب.")
        return
    if member.bot:
        await H["say"](msg, "ما تقدر تعين بوت مسؤول.")
        return
    other = await manager_of_user(bot.db, msg.guild.id, member.id)
    if other is not None and other != role.id:
        await H["say"](msg, f"هذا العضو مسؤول قروب <@&{other}> أصلا ، العضو ما يدير إلا قروب واحد.")
        return
    old = await manager_of_group(bot.db, msg.guild.id, role.id)
    await set_manager(bot.db, msg.guild.id, role.id, member.id)
    await H["say"](msg, f"تم تعيين {member.mention} مسؤول لقروب {role.mention} ✅")
    await log_action(bot, msg.guild, "تعيين مسؤول قروب", role.id, msg.author, member,
                     old=f"<@{old}>" if old else "بدون", new=member.mention)


async def c_remove_manager(bot, msg, args):
    roles = H["roles_in"](msg.guild, args)
    if not roles:
        await H["say"](msg, "مثال: **ازالة مسؤول قروب @الرول**")
        return
    old = await manager_of_group(bot.db, msg.guild.id, roles[0].id)
    ok = await clear_manager(bot.db, msg.guild.id, roles[0].id)
    if not ok:
        await H["say"](msg, "هذا القروب ما له مسؤول.")
        return
    await H["say"](msg, f"تم إزالة مسؤول قروب {roles[0].mention} ✅")
    await log_action(bot, msg.guild, "إزالة مسؤول قروب", roles[0].id, msg.author, old,
                     old=f"<@{old}>", new="بدون")


async def c_list_managers(bot, msg, args):
    rows = await list_managers(bot.db, msg.guild.id)
    if not rows:
        await H["say"](msg, "ما فيه مسؤولين معينين.")
        return
    lines = []
    for role_id, user_id in rows:
        role = msg.guild.get_role(role_id)
        if role is None:
            continue
        limit = await group_limit(bot, msg.guild.id, role_id)
        lines.append(f"• {role.mention} — <@{user_id}> • {group_count(role)}/{limit}")
    await H["say"](msg, "\n".join(lines) or "ما فيه مسؤولين معينين.")


async def c_set_panel(bot, msg, args):
    channel = H["first_channel"](msg.guild, args)
    if not isinstance(channel, discord.TextChannel):
        await H["say"](msg, "اذكر الروم الكتابي ، مثال: **روم لوحة التحكم #الروم**")
        return
    await post_panel(bot, msg.guild, channel)
    await H["say"](msg, f"تم نشر لوحة التحكم في {channel.mention} ✅")
    await log_action(bot, msg.guild, "نشر لوحة التحكم", None, msg.author, note=f"في الروم {channel.mention}")


async def c_set_log(bot, msg, args):
    channel = H["first_channel"](msg.guild, args)
    if not isinstance(channel, discord.TextChannel):
        await H["say"](msg, "اذكر الروم الكتابي ، مثال: **روم لوق القروبات #الروم**")
        return
    await save_log_channel(bot.db, msg.guild.id, channel.id)
    await H["say"](msg, f"تم تحديد {channel.mention} للوق ✅")


def setup(bot, **helpers):
    """تربط الملف بالبوت: تمرر لها من main.py الدوال المساعدة"""
    H.update(helpers)
    H["bot"] = bot
    cmd = helpers["cmd"]
    cmd("تعيين مسؤول قروب", "تعيين مسئول قروب", "تعيين مسؤول جروب", admin=True)(c_set_manager)
    cmd("ازالة مسؤول قروب", "ازالة مسئول قروب", "ازالة مسؤول جروب", admin=True)(c_remove_manager)
    cmd("المسؤولين", "مسؤولين القروبات", admin=True, max_args=0)(c_list_managers)
    cmd("روم لوحة التحكم", "روم لوحة القروبات", admin=True)(c_set_panel)
    cmd("روم لوق القروبات", "روم لوق", admin=True)(c_set_log)
    bot.add_listener(on_member_update, "on_member_update")
