from unittest.mock import AsyncMock, patch

import pytest

import audio
import bot as b
from test_bot import env, vc, URL1, URL2, GUILD_ID, settle
from usage_stats import source, Usage


@pytest.mark.parametrize("path,endpoint", [
    ("album/1/track/2", "tracks/2"),
    ("track/2", "tracks/2"),
    ("album/1", "albums/1/with-tracks"),
    ("playlists/ge.d7aed00b-5de3-4973-873d-a950bd03e0fb", "playlist/ge.d7aed00b-5de3-4973-873d-a950bd03e0fb"),
    ("users/test/playlists/3", "users/test/playlists/3"),
])
def test_yandex(path, endpoint):
    url = "https://music.yandex.ru/" + path + "?utm_source=test"
    t = dict(title="Песня", artists=[dict(name="Автор")], durationMs=123000, id="2")
    album = dict(title="Альбом", volumes=[[t]], tracks=[dict(track=t)])
    single = endpoint.startswith("tracks/")
    with patch("audio.requests.get") as get:
        get.return_value.__enter__.return_value.json.return_value = {"result": [t] if single else album}
        title, tracks = audio.resolve_tracks(url)
        assert get.call_args.args[0] == "https://api.music.yandex.net/" + endpoint
    assert (title is None) == single
    assert audio.is_playlist_url(url) != single
    assert len(tracks) == 1 and tracks[0].duration == 123
    assert source(tracks[0].url) == "yandex"
    assert tracks[0].query == "ytsearch5:Автор - Песня"


async def click(env, view, button, voice=True):
    it = env.interaction(in_voice=voice)
    it.guild_id = GUILD_ID
    it.data = {}
    it.type = b.discord.InteractionType.component
    it.response.send_modal = AsyncMock()
    if await view.interaction_check(it):
        await button.callback(it)
    return it


async def test_repeat_buttons(env):
    await b.play.callback(env.interaction(), URL1)
    view = b.controls[GUILD_ID]
    await click(env, view, view.repeat_track, False)
    assert GUILD_ID not in b.loop_mode
    for button, expected in [(view.repeat_track, b.LOOP_TRACK),
                             (view.repeat_queue, b.LOOP_QUEUE),
                             (view.repeat_queue, b.LOOP_OFF)]:
        it = await click(env, view, button)
        it.response.defer.assert_awaited_once_with()
        it.response.send_message.assert_not_awaited()
        it.followup.send.assert_not_awaited()
        assert b.loop_mode[GUILD_ID] == expected
        view.message.edit.assert_awaited_with(view=view)
        for item, mode in [(view.repeat_track, b.LOOP_TRACK), (view.repeat_queue, b.LOOP_QUEUE)]:
            style = b.discord.ButtonStyle
            assert item.style == (style.success if expected == mode else style.secondary)


async def test_loop_color_after_command_and_next(env):
    for url in (URL1, URL2):
        await b.play.callback(env.interaction(), url)
    view = b.controls[GUILD_ID]
    choice = b.discord.app_commands.Choice(name="вся очередь", value=b.LOOP_QUEUE)
    it = env.interaction()
    await b.loop_cmd.callback(it, choice)
    it.response.send_message.assert_not_awaited()
    it.response.defer.assert_awaited_once_with(ephemeral=True)
    it.delete_original_response.assert_awaited_once()
    assert view.repeat_queue.style == b.discord.ButtonStyle.success
    await click(env, view, view.advance)
    await settle()
    new = b.controls[GUILD_ID]
    assert new is not view
    assert new.repeat_queue.style == b.discord.ButtonStyle.success
    assert new.repeat_track.style == b.discord.ButtonStyle.secondary


async def test_add_track_modal(env):
    await b.play.callback(env.interaction(), URL1)
    view = b.controls[GUILD_ID]
    denied = await click(env, view, view.add_track, False)
    denied.response.send_modal.assert_not_awaited()
    it = await click(env, view, view.add_track)
    modal, = it.response.send_modal.await_args.args
    modal.url._value = URL2
    submit = env.interaction()
    submit.guild_id = GUILD_ID
    submit.type = b.discord.InteractionType.modal_submit
    await modal.on_submit(submit)
    submit.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
    assert [t.url for t in b.queues[GUILD_ID]] == [URL2]
    assert b.controls[GUILD_ID] is view


async def test_search_track_modal(env):
    await b.play.callback(env.interaction(), URL1)
    view = b.controls[GUILD_ID]
    assert view.children[view.children.index(view.add_track) + 1] is view.search_track
    assert view.search_track.row == view.add_track.row
    denied = await click(env, view, view.search_track, False)
    denied.response.send_modal.assert_not_awaited()
    it = await click(env, view, view.search_track)
    modal, = it.response.send_modal.await_args.args
    modal.query._value = "  Песня  "
    submit = env.interaction()
    submit.guild_id = GUILD_ID
    submit.type = b.discord.InteractionType.modal_submit
    submit.user.id = it.user.id
    track = b.Track(URL2, "Песня", URL2, 125)
    with patch.object(b, "search_youtube", return_value=[track]) as lookup:
        await modal.on_submit(submit)
        lookup.assert_called_once_with("Песня")
    submit.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
    reply = submit.followup.send.await_args
    assert reply.kwargs["ephemeral"] and "Песня" in reply.args[0]
    assert not b.queues.get(GUILD_ID)
    choice = env.interaction()
    choice.user.id = it.user.id
    await reply.kwargs["view"].children[0].callback(choice)
    assert list(b.queues[GUILD_ID]) == [track]
    assert b.controls[GUILD_ID] is view


async def test_search_modal_after_disconnect(env):
    await b.play.callback(env.interaction(), URL1)
    view = b.controls[GUILD_ID]
    it = await click(env, view, view.search_track)
    modal, = it.response.send_modal.await_args.args
    b.reset_guild_state(GUILD_ID)
    await modal.on_submit(it)
    it.response.send_message.assert_awaited_once_with("Сеанс завершён.", ephemeral=True)


async def test_player_buttons(env, monkeypatch):
    monkeypatch.delenv("SUPPORT_URL", raising=False)
    await b.play.callback(env.interaction(), URL1)
    view = b.controls[GUILD_ID]
    assert env.text_channel.send.await_args.kwargs["embed"].author.name.startswith("MAXVOL")
    await click(env, view, view.halt, False)
    assert vc(env).is_playing()
    style = b.discord.ButtonStyle
    assert (view.toggle.label, view.toggle.style) == ("Пауза", style.primary)
    await click(env, view, view.toggle)
    assert vc(env).is_paused()
    assert (view.toggle.label, view.toggle.style) == ("Продолжить", style.success)
    await click(env, view, view.toggle)
    assert vc(env).is_playing()
    assert (view.toggle.label, view.toggle.style) == ("Пауза", style.primary)
    it = await click(env, view, view.queue)
    assert it.response.send_message.await_args.kwargs["ephemeral"]
    await b.play.callback(env.interaction(), URL2)
    await click(env, view, view.advance)
    await settle()
    second = b.controls[GUILD_ID]
    assert second is not view
    await click(env, view, view.halt)
    assert vc(env).is_playing()
    it = await click(env, second, second.halt)
    result = it.response.send_message.await_args.kwargs
    assert result["embed"].fields[1].value == "**2**"
    assert len(result["view"].children) == 2
    assert not vc(env).is_playing()
    assert GUILD_ID not in b.sessions


def test_time_excludes_pauses():
    s = b.Listening()
    with patch("bot.time.monotonic", side_effect=[0, 65, 900, 915]):
        s.resume()
        s.pause()
        s.resume()
        s.pause()
    assert b.clock_text(s.seconds) == "01:20"


@pytest.mark.parametrize("reason", ["leave", "timeout"])
async def test_end_and_growth(env, reason, monkeypatch, tmp_path):
    usage = Usage(tmp_path / "usage.json")
    monkeypatch.setattr(b.monitor, "usage", usage)
    monkeypatch.setenv("SUPPORT_URL", "https://example.org/help")
    await b.on_guild_join(env.guild)
    await b.play.callback(env.interaction(), URL1)
    if reason == "timeout":
        vc(env).finish()
        await settle()
        await b.check_inactivity(env.guild, 0)
        await b.check_inactivity(env.guild, b.AUTO_LEAVE_SEC)
        response = env.text_channel.send
    else:
        it = env.interaction()
        await b.leave.callback(it)
        response = it.response.send_message
    assert response.await_args.kwargs["view"].children[0].url == "https://example.org/help"
    assert b.finish_session(GUILD_ID, 1) == {}
    await b.on_guild_remove(env.guild)
    day = next(iter(usage.days.values()))
    assert day["joined"] == day["removed"] == day["sessions"] == day["session_tracks"] == 1


async def test_quiet_play_and_static_duration(env):
    for url in (URL1, URL2):
        it = env.interaction()
        await b.play.callback(it, url)
        it.response.defer.assert_awaited_once_with(ephemeral=True)
        it.delete_original_response.assert_awaited_once()
        it.followup.send.assert_not_awaited()
    view = b.controls[GUILD_ID]
    field = env.text_channel.send.await_args.kwargs["embed"].fields[0]
    assert (field.name, field.value) == ("Длительность", "01:44")
    it = env.interaction()
    it.type = b.discord.InteractionType.component
    await b.pause.callback(it)
    it.response.defer.assert_awaited_once_with()
    it.response.send_message.assert_not_awaited()
    it.delete_original_response.assert_not_awaited()
    await b.resume.callback(env.interaction())
    assert view.message.edit.await_count == 2
    view.message.edit.assert_awaited_with(view=view)
    env.text_channel.send.assert_awaited_once()


async def test_next_button_deletes_previous_panel(env):
    from unittest.mock import AsyncMock
    first, second = AsyncMock(), AsyncMock()
    env.text_channel.send.side_effect = [first, second]
    await b.play.callback(env.interaction(), URL1)
    await b.play.callback(env.interaction(), URL2)
    it = env.interaction()
    it.type = b.discord.InteractionType.component
    await b.controls[GUILD_ID].advance.callback(it)
    await settle()
    it.response.defer.assert_awaited_once_with()
    it.response.send_message.assert_not_awaited()
    it.delete_original_response.assert_not_awaited()
    first.delete.assert_awaited_once()
    second.delete.assert_not_awaited()
    await b.stop.callback(env.interaction())
    await settle()
    second.delete.assert_awaited_once()


@pytest.mark.parametrize("reason", ["leave", "finish"])
async def test_remove_on_end(env, reason):
    await b.play.callback(env.interaction(), URL1)
    message = b.controls[GUILD_ID].message
    if reason == "finish":
        vc(env).finish()
    else:
        await b.leave.callback(env.interaction())
    await settle()
    message.delete.assert_awaited_once()
