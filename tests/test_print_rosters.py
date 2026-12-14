import unittest
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from bot.commands import StaffCommands
from bot.services.rules import RuleError
from test_postgres import Guild


class PrintRostersTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.guild = Guild()
        self.guild.get_role(1).name = "Spain"
        self.guild.get_role(2).name = "Italy"
        self.guild.channel.permissions_for = lambda _: SimpleNamespace(
            view_channel=True, send_messages=True, send_messages_in_threads=True
        )

        @asynccontextmanager
        async def acquire():
            yield SimpleNamespace()

        self.engine = SimpleNamespace(
            config=AsyncMock(), role_ids=AsyncMock(return_value={1, 2, 999})
        )
        self.cog = StaffCommands(
            SimpleNamespace(
                engine=self.engine, db=SimpleNamespace(pool=SimpleNamespace(acquire=acquire))
            )
        )
        self.i = SimpleNamespace(
            guild=self.guild,
            guild_id=self.guild.id,
            channel=self.guild.channel,
            user=SimpleNamespace(id=77),
            response=SimpleNamespace(defer=AsyncMock()),
            followup=SimpleNamespace(send=AsyncMock()),
        )
        staff_patch = patch("bot.commands.require_staff", new_callable=AsyncMock)
        self.staff = staff_patch.start()
        self.addCleanup(staff_patch.stop)

    def player(self, uid, roles, name="Player"):
        member = self.guild.player(uid, roles)
        member.display_name = name
        return member

    async def run_command(self, country=None):
        await self.cog.print_rosters.callback(self.cog, self.i, country)
        return [call.args[0] for call in self.guild.channel.send.call_args_list]

    async def test_prints_live_rosters_alphabetically_without_pings_or_duplicates(self):
        self.player(100, (1,), "Zulu")
        duplicate = self.player(101, (1, 2), "Alpha")
        self.guild.members.append(duplicate)
        self.player(102, (1,)).bot = True
        self.player(103, (3, 8))  # Disabled country and unrelated club.
        self.assertEqual(
            await self.run_command(),
            [
                "**<@&2> — 1 player**\n1. Alpha — <@101>",
                "**<@&1> — 2 players**\n1. Alpha — <@101>\n2. Zulu — <@100>",
            ],
        )
        self.staff.assert_awaited_once_with(self.cog.db, self.i.user, admin=False)
        self.i.response.defer.assert_awaited_once_with(ephemeral=True)
        self.engine.config.assert_awaited_once_with(
            unittest.mock.ANY, self.guild.id, allow_reset=True, allow_paused=True
        )
        for call in self.guild.channel.send.call_args_list:
            self.assertEqual(call.kwargs["allowed_mentions"].to_dict(), {"parse": []})
        self.i.followup.send.assert_awaited_once()
        self.assertTrue(self.i.followup.send.call_args.kwargs["ephemeral"])

    async def test_specific_country_and_empty_roster(self):
        self.player(100, (1,))
        self.assertEqual(
            await self.run_command("2"), ["**<@&2> — 0 players**\nNo players assigned."]
        )

    async def test_names_remain_readable_without_resolving_mentions_and_escape_formatting(self):
        self.player(100, (1,), "**Captain**\n@everyone <@123456789012345678>")
        messages = await self.run_command("1")
        self.assertIn(
            "1. \\*\\*Captain\\*\\* @\u200beveryone <@\u200b123456789012345678> — <@100>",
            messages[0],
        )
        self.assertNotIn("@everyone", messages[0])

    async def test_non_admin_cannot_query_or_post(self):
        self.staff.side_effect = RuleError("This command requires the designated admin role")
        with self.assertRaisesRegex(RuleError, "designated admin"):
            await self.run_command()
        self.engine.config.assert_not_awaited()
        self.engine.role_ids.assert_not_awaited()
        self.guild.channel.send.assert_not_awaited()
        self.assertEqual(await self.cog.print_rosters_countries(self.i, ""), [])

    async def test_invalid_disabled_or_deleted_country_cannot_post(self):
        for country in ("Spain", "3", "8", "999"):
            with self.subTest(country=country):
                with self.assertRaisesRegex(RuleError, "configured national team list"):
                    await self.run_command(country)
        self.guild.channel.send.assert_not_awaited()

    async def test_autocomplete_only_lists_enabled_countries_and_revalidates_selection(self):
        choices = await self.cog.print_rosters_countries(self.i, "ital")
        self.assertEqual([(c.name, c.value) for c in choices], [("Italy", "2")])
        self.engine.role_ids.return_value = {1}
        with self.assertRaisesRegex(RuleError, "configured national team list"):
            await self.run_command(choices[0].value)
        self.guild.channel.send.assert_not_awaited()

    async def test_loads_incomplete_cache_and_splits_long_rosters_without_losing_players(self):
        members = [
            self.player(100000000000000000 + n, (1,), "A long player name " + "x" * 14)
            for n in range(180)
        ]
        self.guild.chunked = False
        self.guild.members.clear()
        self.guild.chunk = AsyncMock(return_value=members)
        messages = await self.run_command("1")
        self.guild.chunk.assert_awaited_once()
        self.assertGreater(len(messages), 1)
        text = "\n".join(messages)
        for message in messages:
            self.assertLessEqual(len(message), 1900)
            self.assertTrue(message.startswith("**<@&1> — 180 players**"))
        for member in members:
            self.assertEqual(text.count(f"<@{member.id}>"), 1)
        self.assertIn(f"180. {members[-1].display_name} — <@{members[-1].id}>", text)

    async def test_missing_countries_and_missing_channel_permissions_do_not_post(self):
        self.engine.role_ids.return_value = set()
        with self.assertRaisesRegex(RuleError, "No national teams configured"):
            await self.run_command()
        self.engine.role_ids.return_value = {1}
        self.guild.channel.permissions_for = lambda _: SimpleNamespace(
            view_channel=True, send_messages=False
        )
        with self.assertRaisesRegex(RuleError, "Send Messages"):
            await self.run_command()
        self.guild.channel.send.assert_not_awaited()

    async def test_direct_messages_cannot_query_or_post(self):
        self.i.guild = None
        with self.assertRaisesRegex(RuleError, "inside your Discord server"):
            await self.run_command()
        self.assertEqual(await self.cog.print_rosters_countries(self.i, ""), [])
        self.engine.role_ids.assert_not_awaited()
        self.guild.channel.send.assert_not_awaited()
