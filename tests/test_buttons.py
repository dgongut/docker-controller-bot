"""
The buttons inside the messages, and the messages that turn into others.

Phone stands in for Telegram and the app: it takes the rich messages the bot
sends, reads them the way Telegram does, keeps what is on screen, and hands a
message back with a press as the API would. The bot's own queue, dispatcher
and text handler run for real.
"""

import contextlib
import html
import json
import os
import re
import threading
import time
from datetime import datetime
from unittest.mock import MagicMock

import telebot
from telebot.apihelper import ApiTelegramException
from telebot.types import InlineKeyboardButton, InlineKeyboardMarkup

import harness
import i18n
from harness import Rich

dcb, store, _root = harness.load_bot(env={"LANGUAGE": "ES", "BUTTON_COLUMNS": "3"})
import buttons
import callback_registry
from docker_compose_manager import ComposeProjectInfo
import formatting
import schedules
import test_bot as tb
import test_listing as tl

ADMIN = int(str(dcb.TELEGRAM_ADMIN).split(",")[0])
HOST = tb.HOST_FIXTURE[0]["id"]


def text(key, *args):
	return i18n.get_text(key, *args)


def plain(content):
	"""What is read of a text, whatever its markup, its blank lines and its spaces."""
	return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", "", content))).strip()


def received(blocks):
	"""A message as telebot hands it over, from what Telegram would answer."""
	return telebot.types.Message.de_json({
		"message_id": 1, "date": 1, "chat": {"id": ADMIN, "type": "private"}, "rich_message": {"blocks": blocks}})


class Phone:
	"""The chat with the administrator, as they see it."""

	def __init__(self, refuses_rich=False):
		self.screen, self.log, self.refuses_rich = {}, [], refuses_rich
		self.next_id = 900
		self.edits = {}
		# The ones over 48 hours old, which Telegram does not let be deleted.
		self.old = set()
		# What each message sent made its phone do. An edit makes no sound.
		self.rang = {}
		# Each edit a second after the one before, unless a test stops the clock.
		self.clock, self.tick = int(time.time()), 1
		# The queue does one thing at a time, whoever asks.
		self._turn = threading.RLock()

	def __enter__(self):
		# Its messages are numbered from the start in every test.
		dcb._shown.clear()
		dcb._left_messages.clear()
		dcb._unsaid.clear()
		dcb.action_lines._lines.clear()
		# A restart of a stand-in, in another test, whose events never come:
		# for half a minute the next start or stop was taken for one of them.
		dcb.own_restarts._restarts.clear()
		for message_id in range(self.next_id, self.next_id + 50):
			dcb.clear_start_origin(ADMIN, message_id)
			dcb.clear_trail(ADMIN, message_id)
			dcb.clear_container_cache(ADMIN, message_id)
			dcb.clear_update_data(ADMIN, message_id)
			dcb.delete_cache_item(dcb._companions_key(ADMIN, message_id))
		self._reading, dcb.READING_SECONDS = dcb.READING_SECONDS, 0
		self._bot = {name: getattr(dcb.bot, name) for name in (
			"send_message", "send_rich_message", "edit_message_text", "edit_message_reply_markup", "edit_message_media",
			"delete_message", "send_document", "answer_callback_query")}
		self._add = dcb.message_queue.add_message
		dcb.message_queue.add_message = self._run
		dcb.bot.send_message = lambda chat_id, message, reply_markup=None, **kw: self._send(message, reply_markup, **kw)
		dcb.bot.send_rich_message = lambda chat_id, rich, **kw: self._send(None, None, rich, **kw)
		dcb.bot.edit_message_text = self._edit
		dcb.bot.edit_message_reply_markup = self._edit_markup
		dcb.bot.edit_message_media = self._media
		dcb.bot.delete_message = self._delete
		dcb.bot.send_document = lambda chat_id, **kw: self.log.append(("document", None)) or MagicMock()
		dcb.bot.answer_callback_query = lambda *a, **kw: None
		return self

	def __exit__(self, *exc):
		dcb.message_queue.add_message = self._add
		dcb.READING_SECONDS = self._reading
		for name, value in self._bot.items():
			setattr(dcb.bot, name, value)
		for clear in (dcb.clear_text_input_state, dcb.clear_command_request_state, dcb.clear_port_check_request_state,
					schedules.forget_state):
			clear(ADMIN)

	def _run(self, func, *args, wait_for_result=False, idempotent=True, **kwargs):
		try:
			with self._turn:
				return func(*args, **kwargs)
		except ApiTelegramException:
			return None

	def _refuse(self, why):
		raise ApiTelegramException("x", None, {"error_code": 400, "description": f"Bad Request: {why}"})

	def _content(self, message, markup, rich):
		if rich is None:
			tb._assert_telegram_html(message, message[:60])
			return {"text": message, "markup": markup if isinstance(markup, InlineKeyboardMarkup) and markup.keyboard else None, "blocks": None}
		if self.refuses_rich:
			self._refuse("rich messages are not allowed here")
		return {"text": None, "markup": None, "blocks": Rich(rich.html).blocks}

	def _handed(self, message_id):
		sent = MagicMock(message_id=message_id)
		sent.chat.id = ADMIN
		return sent

	def _send(self, message, markup, rich=None, disable_notification=False, **kw):
		content = self._content(message, markup, rich)
		self.next_id += 1
		self.screen[self.next_id] = content
		self.log.append(("send", self.next_id))
		self.rang[self.next_id] = not disable_notification
		return self._handed(self.next_id)

	def _edit(self, message=None, chat_id=None, message_id=None, rich_message=None, reply_markup=None, **kw):
		if message_id not in self.screen:
			self._refuse("message to edit not found")
		content = self._content(message, reply_markup, rich_message)
		if content == self.screen[message_id]:
			self._refuse("message is not modified")
		self.screen[message_id] = content
		self.clock += self.tick
		self.edits[message_id] = self.clock
		self.log.append(("edit", message_id))
		return self._handed(message_id)

	def _edit_markup(self, chat_id, message_id, reply_markup=None):
		if message_id in self.screen and self.screen[message_id]["blocks"] is not None:
			# Its buttons are in what it says, and this does not reach them.
			self._refuse("message is not modified")
		return self._edit(self.screen.get(message_id, {}).get("text"), chat_id, message_id, reply_markup=reply_markup)

	def _media(self, media, chat_id=None, message_id=None, reply_markup=None):
		self.screen[message_id] = {"text": media.caption, "markup": reply_markup, "blocks": None, "document": media.media.name}
		self.log.append(("edit", message_id))
		return self._handed(message_id)

	def _delete(self, chat_id, message_id):
		if message_id in self.old:
			self._refuse("message can't be deleted for everyone")
		if self.screen.pop(message_id, None) is not None:
			self.log.append(("delete", message_id))

	# What is on screen

	@property
	def last(self):
		return max(self.screen)

	def message(self, message_id):
		content = self.screen[message_id]
		if content["blocks"] is not None:
			return received(content["blocks"])
		handed = MagicMock(spec=telebot.types.Message, json={}, html_text=content["text"], reply_markup=content["markup"])
		return handed

	def reads(self, message_id=None):
		"""Without when a problem happened nor what the bot's log said, which are of the moment, nor the rows of buttons."""
		shown = buttons.without_buttons(buttons.message_html(self.message(message_id or self.last)))
		shown = re.sub(r"<details><summary>📄 .*?</details>", "", shown, flags=re.DOTALL)
		return plain(re.sub(r"(?: · |\n)<tg-time[^>]*>.*?</tg-time>", "", shown, flags=re.IGNORECASE))

	def sounds(self):
		"""What is in the chat, in order, and whether it made a sound."""
		return [(self.reads(message_id), self.rang[message_id]) for message_id in sorted(self.screen)]

	def keyboard(self, message_id=None):
		"""Every row of buttons of a message, wherever it is in it."""
		message = self.message(message_id or self.last)
		return buttons.plain_markup(buttons.message_html(message), buttons.message_markup(message))

	def styles(self, message_id=None):
		return harness.keyboard_styles(self.keyboard(message_id))

	def data(self, message_id=None):
		"""What can be pressed, the names in the text too."""
		return buttons.message_callbacks(self.message(message_id or self.last)) or []

	def labels(self, message_id=None):
		markup = self.keyboard(message_id)
		return harness.keyboard_labels(markup) if markup else []

	# What the administrator does

	def press(self, data, message_id=None):
		message_id = message_id or self.last
		assert data in self.data(message_id), (data, self.data(message_id))
		self.log.clear()
		dcb.button_controller(self.call(data, message_id))

	def call(self, data, message_id):
		"""A press, with its message as it is right now."""
		message = self.message(message_id)
		message.message_id = message.id = message_id
		message.chat = MagicMock(id=ADMIN, type="private", is_forum=False)
		message.date, message.edit_date, message.message_thread_id = int(time.time()), self.edits.get(message_id), None
		call = MagicMock(spec=telebot.types.CallbackQuery)
		call.data, call.id, call.message, call.from_user = data, "q", message, MagicMock(id=ADMIN, username="test")
		return call

	def type(self, typed):
		self.log.clear()
		message = MagicMock(text=typed, message_id=5, message_thread_id=None, reply_to_message=None)
		message.from_user.id, message.from_user.username = ADMIN, "test"
		message.chat.id, message.chat.type, message.chat.is_forum = ADMIN, "private", False
		dcb.handle_text(message)


def _keyboard(*rows):
	return InlineKeyboardMarkup(keyboard=[[InlineKeyboardButton(label, callback_data=data) for label, data in row] for row in rows])


# ============================================================================
# A SCREEN AS A RICH MESSAGE, AND BACK
# ============================================================================

def test_a_screen_is_read_back_as_it_was():
	markup = InlineKeyboardMarkup(keyboard=[
		[buttons.state_button("Sí", True, "a|1"), buttons.state_button("No", False, "a|2")],
		[InlineKeyboardButton('<a> & "b"', callback_data='x|"&<')]])
	message = ('<b>título</b> &lt;1&gt;\nsegunda <a href="https://x.y/?a=1&amp;b=2">línea</a>\n\n'
				"<i>otro</i> <code>párrafo</code>\n<pre>una\n\n  dos   tres</pre>\n\nfinal")
	back = received(Rich(buttons.rich_html(message, markup)).blocks)
	assert buttons.message_html(back) == (
		'<b>título</b> &lt;1&gt;\nsegunda <a href="https://x.y/?a=1&amp;b=2">línea</a>\n\n'
		"<i>otro</i> <code>párrafo</code>\n\n<pre>una\n\n  dos   tres</pre>\n\nfinal")
	keyboard = buttons.message_markup(back)
	assert [(b.text, b.callback_data, b.style) for row in keyboard.keyboard for b in row] == [
		("Sí", "a|1", "success"), ("No", "a|2", "danger"), ('<a> & "b"', 'x|"&<', None)]
	assert buttons.is_rich(back) and not buttons.is_rich(MagicMock())


def test_a_tag_around_several_paragraphs_holds_in_each():
	"""Each paragraph stands alone: Telegram refuses one that leaves a tag open."""
	blocks = Rich(buttons.rich_html("<b>uno <i>dos\n\ntres</i> cuatro\n\n\ncinco</b>", _keyboard([("x", "x")]))).blocks
	assert [plain(buttons._text_html(block["text"])) for block in blocks[:-1]] == ["uno dos", "tres cuatro", "cinco"]


def test_indentation_is_kept():
	"""The tasks of /schedule are indented under their name, and HTML drops spaces at the start of a line."""
	blocks = Rich(buttons.rich_html("<b>1. copia</b>\n  <b>Cron:</b> @daily", _keyboard([("x", "x")]))).blocks
	assert "\n\u00a0\u00a0" in re.sub(r"<[^>]+>", "", buttons._text_html(blocks[0]["text"])), blocks


def test_the_rows_are_the_ones_asked_for():
	"""
	A long name shares its row like any other, cut if it has to be: given one
	of its own, it left the short one beside it alone, and the columns chosen
	in /settings meant nothing.
	"""
	rows = [[("📦 media (3)", "a"), ("🟢 cache", "b")], [("💚 sano", "c"), ("🟢 un-contenedor-con-nombre-largo", "d")]]
	back = buttons.message_markup(received(Rich(buttons.rich_html("x", _keyboard(*rows))).blocks))
	assert [[button.callback_data for button in row] for row in back.keyboard] == [["a", "b"], ["c", "d"]]


LAYOUT = "\n".join((
	formatting.title("🫡 <i>Bot</i>", 1), "v5", "", "un <b>párrafo</b>", "con dos líneas",
	formatting.title("Parte", 3), formatting.bullets(["uno", "<b>dos</b>\n1.0 → <b>1.1</b>", "a &lt; b"]),
	formatting.table([("CPU", "0.0%"), ("ls\npwd", "")]), formatting.table([("8080", "web")], ("Puerto", "Contenedor")),
	formatting.folded("Log", "<pre>uno\n  dos</pre>\n" + formatting.bullets(["x"])), "<hr/>",
	formatting.footer(f"visto {formatting.time_ago(1766620800, 'hace 1 h')}\nfin")))


def test_titles_lists_tables_and_folded_parts_are_blocks():
	blocks = Rich(buttons.rich_html(LAYOUT)).blocks
	assert [block["type"] for block in blocks] == [
		"heading", "paragraph", "paragraph", "heading", "list", "table", "table", "details", "divider", "footer"], blocks
	assert [block["size"] for block in blocks if block["type"] == "heading"] == [1, 3], blocks
	assert [cell.get("is_header") for cell in blocks[6]["cells"][0]] == [True, True], blocks[6]
	assert [block["type"] for block in blocks[7]["blocks"]] == ["pre", "list"], blocks[7]


def test_what_a_message_is_laid_out_with_is_read_back_as_it_was():
	"""Going back paints a screen again from what Telegram hands over."""
	for screen in (LAYOUT, "🖥️ <b>nas</b> · " + formatting.title("Título") + "\ntexto"):
		once = buttons.rich_html(screen)
		handed = received(Rich(once).blocks)
		assert buttons.rich_html(buttons.message_html(handed)) == once, buttons.message_html(handed)


def test_why_a_host_does_not_answer_is_a_quote():
	for reason, kind in (("connection refused", "blockquote"), ("x &lt;b&gt; " * 40, "expandable_blockquote")):
		once = buttons.rich_html(text("host_down", "nas", "hace 2 min", reason))
		blocks = Rich(once).blocks
		assert [block["type"] for block in blocks] == ["heading", "paragraph", kind, "paragraph"], blocks
		assert buttons.rich_html(buttons.message_html(received(blocks))) == once, buttons.message_html(received(blocks))
	# Nothing to quote, no quote: Telegram refuses an empty one.
	screen = text("list_host_unreachable", "nas", "")
	assert [block["type"] for block in Rich(buttons.rich_html(screen)).blocks] == ["heading"], screen
	assert "blockquote" not in buttons.plain_html(screen), screen


def test_a_date_is_never_longer_than_telegram_takes():
	"""One character more and it refuses the whole message: no /info arrived, neither rich nor plain."""
	assert formatting.time_ago(1766620800, "x" * 32) == "x" * 32
	assert Rich(buttons.rich_html(formatting.time_ago(1766620800, "x" * 31))).blocks
	for language in ("es", "en", "de", "it", "nl", "ru", "gl", "cat"):
		with open(os.path.join(harness.SRC, "locale", f"{language}.json"), encoding="utf-8") as file:
			texts = json.load(file)
		for unit in ("info_days", "info_hours", "info_minutes", "info_seconds"):
			for key in ("info_ago", "time_in"):
				said = texts[key].replace("$1", texts[unit].replace("$1", "365" if unit == "info_days" else "59"))
				assert len(said) <= formatting.DATE_TEXT_MAX and "$" not in said, (language, key, said)


def test_where_there_are_no_blocks_the_same_text_is_read():
	tb._assert_telegram_html(LAYOUT)
	assert buttons.plain_html(LAYOUT) == (
		"<b>🫡 <i>Bot</i></b>\nv5\n\nun <b>párrafo</b>\ncon dos líneas\n<b>Parte</b>\n• uno\n• <b>dos</b>\n   1.0 → <b>1.1</b>\n• a &lt; b\n"
		"CPU: 0.0%\nls\npwd\n8080 · web\n<b>Log</b>\n<pre>uno\n  dos</pre>\n• x\n\n"
		'visto <tg-time unix="1766620800" format="r">hace 1 h</tg-time>\nfin'), buttons.plain_html(LAYOUT)


def test_the_host_goes_under_the_title():
	screen = "🖥️ <b>nas</b> · " + formatting.title("Reiniciar") + "\nPulsa en uno"
	kinds = [(block["type"], plain(buttons._text_html(block["text"]))) for block in Rich(buttons.rich_html(screen)).blocks]
	assert kinds == [("heading", "Reiniciar"), ("paragraph", "🖥️ nas Pulsa en uno")], kinds
	assert buttons.plain_html(screen) == "<b>Reiniciar</b>\n🖥️ <b>nas</b>\nPulsa en uno"


def test_every_text_is_one_telegram_takes_in_every_language():
	"""With its blocks and without them, whatever goes in its places."""
	for language in ("es", "en", "de", "it", "nl", "ru", "gl", "cat"):
		with open(os.path.join(harness.SRC, "locale", f"{language}.json"), encoding="utf-8") as file:
			for key, value in json.load(file).items():
				if not key.startswith(("menu_", "debug_")):
					tb._assert_telegram_html(re.sub(r"\$\d", "x", value), f"{language}: {key}")


def test_a_problem_says_where_what_and_when_on_one_line():
	"""Three short facts on three lines read as loose ends."""
	crash = _event("die")
	crash["Actor"]["Attributes"]["exitCode"] = "1"
	tb._with_hosts(tb.HOST_FIXTURE, unreachable=())
	original = dcb.is_muted
	dcb.is_muted = lambda: False
	monitor = dcb.DockerEventMonitor("h_nas")
	monitor._last_logs = monitor._last_health_output = lambda container_id: None
	try:
		for events, line, said in (((crash,), f"🖥️ nas · {text('info_exit_code')} 1 · ", None),
									((_event("oom"), crash), "🖥️ nas · ", text("container_oom", "x").split("\n")[-1]),
									((_event("health_status: unhealthy"),), "🖥️ nas · ", text("container_unhealthy", "x").split("\n")[-1]),
									((_event("health_status: healthy"),), "🖥️ nas · ", None)):
			with Phone() as phone:
				for one in events:
					monitor._handle_event(one)
				title, facts = phone.screen[phone.last]["blocks"][:2]
				lines = buttons._text_html(facts["text"]).split("\n")
				assert title["type"] == "heading" and plain(lines[0]).startswith(line.strip()) and "<tg-time" in lines[0], phone.screen
				assert lines[1:] == ([said] if said else []), lines
	finally:
		dcb.is_muted = original
		tb._restore_hosts()


def test_a_notice_of_a_failure_has_a_title_and_what_can_be_done():
	"""And no Close: it is what happened, and stays in the chat."""
	monitor, undo = _events({})
	monitor._inspect = lambda container_id: MagicMock(logs=lambda **kw: b"ERROR: <sin base de datos>\nfin")
	crash = _event("die")
	crash["Actor"]["Attributes"]["exitCode"] = "1"
	try:
		with Phone() as phone:
			monitor._handle_event(crash)
			blocks = phone.screen[phone.last]["blocks"]
			assert [block["type"] for block in blocks] == ["heading", "paragraph", "details", "buttons"], blocks
			assert plain(buttons._text_html(blocks[2]["summary"])) == text("container_last_logs"), blocks
			assert "<sin base de datos>" in phone.reads() and [data.rsplit("|", 1)[0] for data in phone.data()] == ["open", "noticeLogs", "act|run"], phone.data()
	finally:
		undo()


def test_every_settings_screen_is_one_telegram_takes_in_every_language():
	tb._with_hosts(tb.HOST_FIXTURE)
	language = store.get("bot.language")
	try:
		for code in dcb.SUPPORTED_LANGUAGES:
			store.set("bot.language", code)
			screens = [dcb.build_settings(), dcb.build_settings_updates(), dcb.build_settings_updates("times"),
						dcb.build_settings_telemetry(), dcb.build_telemetry_preview(), dcb.build_settings_hosts(),
						dcb.build_settings_host("h_nas"), dcb.build_settings_host_remove("h_nas"), dcb.build_start_menu()]
			for message, markup in screens:
				back = received(Rich(buttons.rich_html(message, markup)).blocks)
				assert plain(buttons.message_html(back)) == plain(message), (code, message[:80])
				# With nothing between them, the ones that end a text and the ones under it are the same.
				every = lambda text, markup: harness.keyboard_callbacks(buttons.plain_markup(text, markup))
				assert every(buttons.message_html(back), buttons.message_markup(back)) == every(message, markup)
	finally:
		store.set("bot.language", language)
		tb._restore_hosts()


# ============================================================================
# WHAT A COLOR SAYS
# ============================================================================

def test_a_switch_is_green_or_red():
	was = store.get("bot.multi_selection")
	try:
		for value, style in ((True, "success"), (False, "danger")):
			store.set("bot.multi_selection", value)
			assert harness.keyboard_styles(dcb.build_settings()[1])[text("button_settings_multi_selection")] == style
	finally:
		store.set("bot.multi_selection", was)


def test_a_container_has_its_icon_and_no_color():
	"""A list of names in green and red did not read as containers."""
	containers = [tb._container("web", "running"), tb._container("parado", "exited")]
	tb._with_hosts([tb.HOST_FIXTURE[0]], unreachable=())
	try:
		_text, markup, _listed = dcb.picker_screen(containers, "Logs", host_id=HOST)
	finally:
		tb._restore_hosts()
	styles = harness.keyboard_styles(markup)
	assert "🟢 web" in styles and "🔴 parado" in styles and not any(styles.values()), styles
	listed = dcb.build_generic_keyboard([["h:abc12", "web"], ["h:def34", "cache"]], {"h:abc12"}, None, "Update")
	styles = harness.keyboard_styles(listed)
	assert styles["✅ web"] is None and styles["➕ cache"] is None, styles


def test_what_deletes_is_red():
	assert harness.keyboard_styles(dcb.create_confirm_keyboard("delete|x", "button_confirm_delete", style=buttons.RED))[
		text("button_confirm_delete")] == "danger"
	with Phone() as phone:
		dcb.set_reply_context(ADMIN)
		dcb.confirm_prune("Images", HOST)
		assert phone.styles()[text("button_confirm")] == "danger", phone.styles()
		dcb.clear_reply_context()


# ============================================================================
# ONE MESSAGE THAT CHANGES, INSTEAD OF ONE DELETED AND ANOTHER SENT
# ============================================================================

def _prune_answers(result):
	owner = MagicMock()
	owner.prune_images.side_effect = lambda: result
	owner.prune_preview.return_value = None
	original = dcb.manager
	dcb.manager = lambda host_id=None: owner
	return lambda: setattr(dcb, "manager", original)


def test_a_prune_is_one_message_from_the_menu_to_what_it_freed():
	tb._with_hosts([tb.HOST_FIXTURE[0]], unreachable=())
	undo = _prune_answers(("liberado", "imagen a\nimagen b", True))
	try:
		with Phone() as phone:
			dcb.set_reply_context(ADMIN)
			dcb.send_prune_menu()
			dcb.clear_reply_context()
			menu, first = phone.last, phone.data()
			phone.press(f"prune|confirmPruneImages|{HOST}")
			assert phone.log == [("edit", menu)], phone.log
			assert phone.data() == [f"prune|pruneImages|{HOST}", dcb.PREVIOUS_SCREEN, "cerrar"], phone.data()
			assert text("button_close") in phone.labels() and text("button_cancel") not in phone.labels()

			# Back is the same menu, on the same message.
			phone.press(dcb.PREVIOUS_SCREEN)
			assert phone.log == [("edit", menu)] and phone.data() == first, (phone.log, phone.data())
			phone.press(f"prune|confirmPruneImages|{HOST}")
			phone.press(f"prune|pruneImages|{HOST}")
			assert {kind for kind, _ in phone.log} == {"edit"}, phone.log
			assert list(phone.screen) == [menu] and phone.screen[menu]["document"].endswith(".txt"), phone.screen
	finally:
		undo()
		tb._restore_hosts()


def test_a_question_with_nothing_behind_it_is_cancelled():
	"""Back needs somewhere to go: a question sent on its own only has Cancel."""
	with Phone() as phone:
		dcb.set_reply_context(ADMIN)
		dcb.confirm_prune("Images", HOST)
		dcb.clear_reply_context()
		assert phone.data() == [f"prune|pruneImages|{HOST}", "cerrar"], phone.data()
		assert text("button_cancel") in phone.labels() and text("button_close") not in phone.labels()


def test_closing_leaves_nothing():
	with Phone() as phone:
		dcb.set_reply_context(ADMIN)
		dcb.send_prune_menu()
		dcb.clear_reply_context()
		phone.press("cerrar")
		assert not phone.screen and phone.log[-1][0] == "delete", phone.log


def test_what_follows_something_typed_is_at_the_end_of_the_chat():
	"""
	The question may be far above by then, with notifications arriving while
	it was answered: painted on it, the next step was out of sight.
	"""
	original = (dcb.name_by_reference, dcb.locate_container_on_host, dcb.execute_command, dcb.send_picker)
	ran, listed = [], []
	dcb.send_picker = lambda action, **kw: listed.append(action) or dcb.send_message(message="lista")
	dcb.name_by_reference = lambda ref, since: ("nginx", None)
	dcb.locate_container_on_host = lambda host_id, name: ("abc12", None)
	dcb.execute_command = lambda ref, name, command, **kw: ran.append(command)
	ref = dcb.make_ref(HOST, "abc12")
	try:
		with Phone() as phone:
			dcb.set_reply_context(ADMIN)
			dcb.send_message(message="elige", reply_markup=_keyboard([("nginx", f"askCommand|{ref}")], [("x", "cerrar")]))
			dcb.clear_reply_context()
			picker = phone.last
			phone.press(f"askCommand|{ref}")
			assert phone.data() == [dcb.PREVIOUS_SCREEN, "cerrar"] and phone.last == picker
			# Nothing typed yet: back is the list, on the same message, and
			# what is typed afterwards is no answer to a question left behind.
			phone.press(dcb.PREVIOUS_SCREEN)
			assert phone.data() == [f"askCommand|{ref}", "cerrar"] and phone.reads() == "elige", phone.data()
			assert dcb.load_command_request_state(ADMIN) is None
			phone.press(f"askCommand|{ref}")
			dcb.bot.send_message(ADMIN, "un aviso mientras tanto")
			notice = phone.last
			phone.type("ls -la")
			assert picker not in phone.screen and phone.last > notice and "ls -la" in phone.reads(), phone.screen
			confirmation = phone.last

			# Back from confirming is typing it again, and back from there a list.
			phone.press(next(data for data in phone.data() if data.startswith("execBack|")))
			assert phone.last == confirmation and phone.data() == [f"pickFrom|Exec|{ref}", "cerrar"]
			assert dcb.load_command_request_state(ADMIN)
			phone.press(f"pickFrom|Exec|{ref}")
			assert listed == ["Exec"] and phone.last == confirmation and dcb.load_command_request_state(ADMIN) is None
			assert ran == []
	finally:
		dcb.name_by_reference, dcb.locate_container_on_host, dcb.execute_command, dcb.send_picker = original


def test_a_command_that_runs_is_answered_on_its_question():
	original, wait = dcb.manager_for, dcb.EXEC_WAIT_SECONDS
	owner = MagicMock()
	owner.execute_command.side_effect = lambda **kw: time.sleep(0.3) or ("hola", 0)
	dcb.manager_for = lambda ref: owner
	try:
		for limit in (5, 0.05):
			# In time, and after the notice that it is still running.
			dcb.EXEC_WAIT_SECONDS = limit
			with Phone() as phone:
				dcb.set_reply_context(ADMIN)
				asked = dcb.send_message(message="¿seguro?", reply_markup=_keyboard([("sí", "x")])).message_id
				dcb.leave_message(asked)
				dcb.execute_command(dcb.make_ref(HOST, "abc12"), "nginx", "echo hola")
				dcb.drop_vacant_message()
				dcb.clear_reply_context()
				time.sleep(0.6)
				assert "hola" in phone.reads() and len(phone.screen) == (1 if limit == 5 else 2), (phone.log, phone.screen)
				assert min(phone.screen) == asked, phone.screen
	finally:
		dcb.manager_for, dcb.EXEC_WAIT_SECONDS = original, wait


def test_a_setting_that_is_typed_goes_back_to_its_screen():
	with Phone() as phone:
		dcb.set_reply_context(ADMIN)
		dcb.send_settings_menu()
		dcb.clear_reply_context()
		menu, main = phone.last, phone.data()
		phone.press("settingsAskChannel")
		assert phone.last == menu and phone.data() == ["cancelTextInput", "cerrar"], phone.data()
		phone.press("cancelTextInput")
		assert phone.last == menu and phone.data() == main and dcb.load_text_input_state(ADMIN) is None

		phone.press("settingsUpdates")
		phone.press("settingsAskInterval")
		phone.type("7")
		assert menu not in phone.screen and "settingsUpdateEvery" in phone.data(), phone.log
		assert dcb.update_interval_hours() == 7
		store.set("bot.check_update_every_hours", 4.0)


def test_changing_only_the_buttons_keeps_the_text():
	"""They are part of the message now: ticking a container paints all of it again."""
	pairs = [[dcb.make_ref(HOST, "abc12"), "nginx"], [dcb.make_ref(HOST, "def34"), "plex"]]
	original = (dcb.name_by_reference, dcb.locate_container_on_host, dcb.confirm_update)
	dcb.name_by_reference = lambda ref, since: (dict(pairs)[ref], None)
	dcb.locate_container_on_host = lambda host_id, name: ({"nginx": "abc12", "plex": "def34"}[name], None)
	dcb.confirm_update = lambda ref, name: dcb.send_message(
		message=name, reply_markup=dcb.create_confirm_keyboard(f"update|{ref}", "button_confirm_update"))
	try:
		with Phone() as phone:
			dcb.set_reply_context(ADMIN)
			dcb.send_update_list(pairs)
			dcb.clear_reply_context()
			listed, message = phone.last, phone.reads()
			assert "➕ nginx" in phone.labels()
			phone.press(f"toggleUpdate|{pairs[0][0]}")
			assert "✅ nginx" in phone.labels() and "➕ plex" in phone.labels(), phone.labels()
			assert phone.reads() == message and phone.log == [("edit", listed)]

			# To the confirmation and back, the list goes on working.
			phone.press(f"confirmUpdate|{pairs[0][0]}")
			assert phone.last == listed and phone.reads() == "nginx"
			phone.press(dcb.PREVIOUS_SCREEN)
			assert phone.reads() == message and "✅ nginx" in phone.labels()
			phone.press(f"toggleUpdate|{pairs[1][0]}")
			assert "✅ plex" in phone.labels(), phone.labels()
	finally:
		dcb.name_by_reference, dcb.locate_container_on_host, dcb.confirm_update = original


def test_a_task_is_made_going_back_and_forth():
	tb._with_hosts([tb.HOST_FIXTURE[0]], unreachable=())
	for task in dcb.schedule_manager.all():
		dcb.schedule_manager.delete(task["id"])
	try:
		with Phone() as phone:
			dcb.set_reply_context(ADMIN)
			schedules.send_menu()
			dcb.clear_reply_context()
			phone.press("schedAdd")
			phone.press("schedBack")
			assert "schedAdd" in phone.data() and schedules.load_state(ADMIN) is None, "de la primera se vuelve al menú"

			phone.press("schedAdd")
			state = lambda: schedules.load_state(ADMIN)
			asked = [state()["asking"]]
			answers = {"name": "silencio", "cron": "@daily", "minutes": "10"}
			while state()["asking"] != "confirm":
				before = phone.last
				if state()["asking"] == "action":
					phone.press("schedAnswer|mute")
					assert phone.last == before, "pulsando se queda en su mensaje"
				else:
					phone.type(answers[state()["asking"]])
					assert phone.last > before, "escribiendo, uno nuevo"
				asked.append(state()["asking"])
				assert len(phone.screen) == 1, (asked, phone.log)
			for field in reversed(asked[:-1]):
				phone.press("schedBack")
				assert state()["asking"] == field and field not in state()["task"], (field, state())
			phone.press("schedCancel")
			assert state() is None and not phone.screen
	finally:
		tb._restore_hosts()


def test_editing_a_task_goes_back_to_it():
	task = dcb.schedule_manager.add({"name": "silencio", "cron": "@daily", "action": "mute", "minutes": 5})
	try:
		with Phone() as phone:
			dcb.set_reply_context(ADMIN)
			schedules.send_task(task)
			dcb.clear_reply_context()
			screen, shown = phone.last, phone.data()
			assert phone.styles()[text("schedule_button_disable")] == "danger"
			phone.press(f"schedField|{task['id']}|cron")
			assert phone.data()[-2:] == ["schedBack", "schedCancel"]
			phone.press("schedBack")
			assert phone.last == screen and phone.data() == shown and schedules.load_state(ADMIN) is None
	finally:
		dcb.schedule_manager.delete(task["id"])


def test_where_rich_messages_are_refused_the_buttons_go_under():
	with Phone(refuses_rich=True) as phone:
		dcb.set_reply_context(ADMIN)
		dcb.send_settings_menu()
		dcb.clear_reply_context()
		menu = phone.last
		assert phone.screen[menu]["blocks"] is None and "settingsUpdates" in phone.data()
		phone.press("settingsUpdates")
		assert phone.last == menu and "settingsAskInterval" in phone.data(), phone.data()


def test_a_message_that_can_no_longer_be_edited_is_sent_again():
	with Phone() as phone:
		dcb.set_reply_context(ADMIN)
		dcb.leave_message(77)
		dcb.send_message(message="hola")
		dcb.drop_vacant_message()
		dcb.clear_reply_context()
		assert phone.log == [("send", phone.last)] and phone.reads() == "hola", phone.log


def test_only_the_chat_being_answered_paints_on_the_message_left():
	"""A notice for another chat —the notification channel— is a message of its own."""
	with Phone() as phone:
		dcb.set_reply_context(ADMIN)
		left = dcb.send_message(message="menú").message_id
		dcb.leave_message(left)
		dcb.send_message(chat_id=-100, message="aviso")
		assert phone.screen[left]["text"] == "menú"
		dcb.send_message(message="respuesta")
		dcb.clear_reply_context()
		assert phone.screen[left]["text"] == "respuesta"


def test_the_notice_of_a_stop_is_painted_on_the_line_that_announced_it():
	"""
	"Stopping…" was deleted and "stopped" sent beside it. The event may come
	while the stop is still being waited for, or just after.
	"""
	stops = []
	owner = MagicMock(host_id=HOST)
	monitor = dcb.DockerEventMonitor(HOST)
	died = {"Type": "container", "Action": "die", "id": "abc12",
			"Actor": {"ID": "abc12", "Attributes": {"name": "nginx", "exitCode": "0"}}}
	original = (dcb.manager_for, dcb.is_muted, dcb.TELEGRAM_GROUP, dcb.action_lines.GRACE_SECONDS)
	dcb.manager_for = lambda ref: owner
	dcb.is_muted = lambda: False
	try:
		for during in (True, False):
			owner.stop_container.side_effect = lambda **kw: monitor._handle_event(died) if during else None
			with Phone() as phone:
				dcb.TELEGRAM_GROUP = str(ADMIN)
				dcb.set_reply_context(ADMIN)
				dcb.stop(dcb.make_ref(HOST, "abc12"), "nginx")
				dcb.clear_reply_context()
				if not during:
					monitor._handle_event(died)
				assert [kind for kind, _ in phone.log] == ["send", "edit"], (during, phone.log)
				assert len(phone.screen) == 1 and "nginx" in phone.reads(), phone.screen
				stops.append(phone.reads())
		assert stops[0] == stops[1] and stops[0] != plain(text("stopping", "nginx")), stops

		# Notified in a channel, the line is not theirs to use, and goes.
		dcb.action_lines.GRACE_SECONDS = 0.05
		owner.stop_container.side_effect = lambda **kw: None
		with Phone() as phone:
			dcb.TELEGRAM_GROUP = "-100"
			dcb.set_reply_context(ADMIN)
			dcb.stop(dcb.make_ref(HOST, "abc12"), "nginx")
			dcb.clear_reply_context()
			monitor._handle_event(died)
			time.sleep(0.3)
			assert [kind for kind, _ in phone.log] == ["send", "send", "delete"], phone.log
	finally:
		dcb.manager_for, dcb.is_muted, dcb.TELEGRAM_GROUP, dcb.action_lines.GRACE_SECONDS = original


# ============================================================================
# WHAT GOES WRONG WHEN TWO THINGS HAPPEN AT ONCE
# ============================================================================

def _events(owner_effects):
	"""A host whose actions run `owner_effects`, its event monitor, and what undoes it."""
	owner = MagicMock(host_id=HOST)
	for name, effect in owner_effects.items():
		getattr(owner, name).side_effect = effect
	original = (dcb.manager_for, dcb.is_muted, dcb.TELEGRAM_GROUP, dcb.action_lines.GRACE_SECONDS)
	dcb.manager_for = lambda ref: owner
	dcb.is_muted = lambda: False
	dcb.TELEGRAM_GROUP = str(ADMIN)
	dcb.action_lines.GRACE_SECONDS = 0.1

	def undo():
		dcb.manager_for, dcb.is_muted, dcb.TELEGRAM_GROUP, dcb.action_lines.GRACE_SECONDS = original
	return dcb.DockerEventMonitor(HOST), undo


# The code starts the line when there is no host to say before it.
CRASHED = plain(text("container_failed", "nginx", "1")).replace("código", "Código")


def _event(action):
	return {"Type": "container", "Action": action, "id": "abc12",
			"Actor": {"ID": "abc12", "Attributes": {"name": "nginx", "exitCode": "0"}}}


def test_a_stop_while_muted_leaves_no_line_behind():
	"""The monitor took the line and then said nothing, being muted: "Stopping…" stayed for good."""
	real_stop, stop_it = dcb.DockerManager.stop_container, dcb.stop_container
	dcb.stop_container = lambda container: None
	reached = MagicMock(host_id=HOST)
	reached.client.containers.get.return_value = tb._container("nginx", "running")

	def stop(**kw):
		monitor._handle_event(_event("die"))
		return real_stop(reached, **kw)
	monitor, undo = _events({"stop_container": stop})
	dcb.is_muted = lambda: True
	try:
		with Phone() as phone:
			dcb.set_reply_context(ADMIN)
			dcb.stop(dcb.make_ref(HOST, "abc12"), "nginx")
			dcb.clear_reply_context()
			time.sleep(0.3)
			assert [kind for kind, _ in phone.log] == ["send", "edit"], phone.log
			assert phone.reads() == plain(text("stopped_container", "nginx")), phone.reads()
	finally:
		undo()
		dcb.stop_container = stop_it


def test_two_stops_of_the_same_container_leave_one_message():
	"""The second line took the place of the first, which nobody deleted then."""
	monitor, undo = _events({"stop_container": lambda **kw: None})
	try:
		with Phone() as phone:
			dcb.set_reply_context(ADMIN)
			for _ in range(2):
				dcb.stop(dcb.make_ref(HOST, "abc12"), "nginx")
			dcb.clear_reply_context()
			monitor._handle_event(_event("die"))
			time.sleep(0.3)
			assert len(phone.screen) == 1 and phone.reads() != plain(text("stopping", "nginx")), phone.screen
	finally:
		undo()


def test_an_error_after_the_notice_does_not_cover_it():
	"""A stop that times out once the container did stop: both are told."""
	def stop(**kw):
		monitor._handle_event(_event("start"))
		return "no se ha podido"
	monitor, undo = _events({"stop_container": stop})
	try:
		with Phone() as phone:
			dcb.set_reply_context(ADMIN)
			dcb.stop(dcb.make_ref(HOST, "abc12"), "nginx")
			dcb.clear_reply_context()
			first, second = sorted(phone.screen)
			assert phone.reads(first) == plain(text("started_container", "nginx")), phone.screen
			assert phone.reads(second) == "no se ha podido", phone.screen
	finally:
		undo()


def test_a_second_tap_on_a_button_already_pressed_does_nothing():
	"""
	The message used to be gone by then. Painted over instead, the second
	"start" covered the notice of the first, and found nothing to announce.
	"""
	started = []
	monitor, undo = _events({"start_container": lambda **kw: started.append(1) or monitor._handle_event(_event("start"))})
	original = (dcb.name_by_reference, dcb.locate_container_on_host)
	dcb.name_by_reference = lambda ref, since: ("nginx", None)
	dcb.locate_container_on_host = lambda host_id, name: ("abc12", None)
	data = f"run|{dcb.make_ref(HOST, 'abc12')}"
	try:
		with Phone() as phone:
			dcb.set_reply_context(ADMIN)
			dcb.send_message(message="info", reply_markup=_keyboard([("iniciar", data)], [("x", "cerrar")]))
			dcb.clear_reply_context()
			menu = phone.last
			# Sent before the app showed the change: Telegram hands over the
			# message as it was, or as it is by now.
			as_it_was = phone.call(data, menu)
			phone.press(data)
			notice = phone.reads()
			for second in (as_it_was, phone.call(data, menu)):
				dcb.button_controller(second)
			time.sleep(0.3)
			assert started == [1] and phone.reads(menu) == notice, (started, phone.screen)
	finally:
		undo()
		dcb.name_by_reference, dcb.locate_container_on_host = original


def test_run_now_goes_on_in_the_message_of_the_task():
	tb._with_hosts([tb.HOST_FIXTURE[0]], unreachable=())
	monitor, undo = _events({"restart_container": lambda **kw: None,
							"execute_command": lambda **kw: time.sleep(0.1) or ("salida", 0)})
	original = schedules.scheduler._container
	schedules.scheduler._container = lambda task: dcb.make_ref(HOST, "abc12")
	try:
		for fields in ({"action": "restart"}, {"action": "exec", "command": "ls", "show_output": True}):
			task = dcb.schedule_manager.add(dict({"name": "t", "cron": "@daily", "container": "nginx", "host": HOST}, **fields))
			with Phone() as phone:
				dcb.set_reply_context(ADMIN)
				schedules.send_task(task)
				dcb.clear_reply_context()
				screen = phone.last
				phone.press(f"schedRun|{task['id']}")
				time.sleep(0.3)
				assert f"schedRun|{task['id']}" in phone.data(screen), (fields, phone.log)
				# What the command printed is a message of its own, below.
				assert len(phone.screen) == (2 if fields["action"] == "exec" else 1), phone.screen
			dcb.schedule_manager.delete(task["id"])
	finally:
		schedules.scheduler._container = original
		undo()
		tb._restore_hosts()


def test_what_a_task_says_is_never_painted_on_another_message():
	"""On its cron or with Run now, each run leaves messages of its own, with their time."""
	tb._with_hosts([tb.HOST_FIXTURE[0]], unreachable=())
	monitor = dcb.DockerEventMonitor(HOST)
	container = tb._container("nginx", "running")
	container.start.side_effect = lambda: monitor._handle_event(_event("start"))
	container.stop.side_effect = lambda **kw: [monitor._handle_event(_event(step)) for step in ("kill", "die")]
	container.restart.side_effect = lambda **kw: [monitor._handle_event(_event(step)) for step in ("kill", "die", "start")]
	owner = dcb.manager(HOST)
	owner.client.containers.get = lambda container_id: container
	original = (schedules.scheduler._container, dcb.is_muted, dcb.TELEGRAM_GROUP, dcb.action_lines.GRACE_SECONDS,
				dcb.DockerManager.prune_images, dcb.DockerManager.execute_command)
	schedules.scheduler._container = lambda task: dcb.make_ref(HOST, "abc12")
	dcb.is_muted, dcb.TELEGRAM_GROUP, dcb.action_lines.GRACE_SECONDS = (lambda: False), str(ADMIN), 0.1
	dcb.DockerManager.prune_images = lambda self: ("limpio", "", True)
	dcb.DockerManager.execute_command = lambda self, **kw: ("salida", 0)
	tasks = {"run": ({}, text("started_container", "nginx")), "stop": ({}, text("stopped_container", "nginx")),
			"restart": ({}, text("restarted_container", "nginx")), "exec": ({"command": "ls", "show_output": True}, "salida"),
			"prune": ({"prune_type": "images", "show_output": True}, "limpio")}
	try:
		for action, (fields, says) in tasks.items():
			where = {} if action == "prune" else {"container": "nginx"}
			task = dcb.schedule_manager.add(dict({"name": action, "cron": "@daily", "action": action, "host": HOST}, **where, **fields))
			for by_hand in (False, True):
				with Phone() as phone:
					dcb.set_reply_context(ADMIN)
					schedules.send_task(task)
					dcb.clear_reply_context()
					screen = phone.last
					if by_hand:
						phone.press(f"schedRun|{task['id']}")
					else:
						schedules.scheduler.run_task(task)
					time.sleep(0.3)
					left = [message_id for message_id in sorted(phone.screen) if message_id != screen]
					assert len(left) == 1 and plain(says) in phone.reads(left[0]), (action, by_hand, phone.sounds())
					assert ("edit", left[0]) not in phone.log and f"schedRun|{task['id']}" in phone.data(screen), (action, by_hand, phone.log)
			dcb.schedule_manager.delete(task["id"])
	finally:
		(schedules.scheduler._container, dcb.is_muted, dcb.TELEGRAM_GROUP, dcb.action_lines.GRACE_SECONDS,
			dcb.DockerManager.prune_images, dcb.DockerManager.execute_command) = original
		tb._restore_hosts()


def test_back_from_update_all_ticks_nothing():
	"""It showed the list unticked with everything still counted: ticking one left the others to be updated."""
	pairs = [[dcb.make_ref(HOST, ref), name] for ref, name in (("abc12", "nginx"), ("def34", "plex"), ("aaa56", "db"))]
	original = (dcb.name_by_reference, dcb.locate_container_on_host)
	dcb.name_by_reference = lambda ref, since: (dict(pairs)[ref], None)
	dcb.locate_container_on_host = lambda host_id, name: (next(dcb.ref_id(r) for r, n in pairs if n == name), None)
	try:
		with Phone() as phone:
			dcb.set_reply_context(ADMIN)
			dcb.send_update_list(pairs)
			dcb.clear_reply_context()
			phone.press(f"toggleUpdate|{pairs[2][0]}")
			phone.press(next(data for data in phone.data() if data.startswith("updateEverything|")))
			phone.press(dcb.PREVIOUS_SCREEN)
			assert "✅ db" in phone.labels() and "➕ plex" in phone.labels(), phone.labels()
			phone.press(f"toggleUpdate|{pairs[0][0]}")
			assert [label for label in phone.labels() if label.startswith("✅")] == ["✅ nginx", "✅ db"], phone.labels()
	finally:
		dcb.name_by_reference, dcb.locate_container_on_host = original


def test_a_long_list_of_ports_from_start_reads_from_top_to_bottom():
	"""Its last piece, the one with the buttons, was painted on the menu, above the first."""
	tb._with_hosts([tb.HOST_FIXTURE[0]], unreachable=())
	original = (dcb.DockerManager.list_containers, dcb.port_manager.get_container_ports)
	dcb.DockerManager.list_containers = lambda self, comando="", **kw: [
		tb._container(f"contenedor-{number}", "running") for number in range(150)]
	dcb.port_manager.get_container_ports = lambda container: ([("8000", "80/tcp")], False)
	try:
		with Phone() as phone:
			dcb.set_reply_context(ADMIN)
			dcb.send_start_menu()
			dcb.clear_reply_context()
			phone.press("startCommand|ports")
			first, *_rest, last = sorted(phone.screen)
			assert plain(text("ports_list_header")) in phone.reads(first), phone.reads(first)[:80]
			assert "cerrar" in phone.data(last) and "cerrar" not in phone.data(first), phone.data(last)
	finally:
		dcb.DockerManager.list_containers, dcb.port_manager.get_container_ports = original
		tb._restore_hosts()


def test_a_second_tap_on_back_keeps_the_screen():
	"""It found nothing kept to go back to any more, and closed what had just been restored."""
	with Phone() as phone:
		dcb.set_reply_context(ADMIN)
		dcb.send_settings_menu()
		dcb.clear_reply_context()
		menu, main = phone.last, phone.data()
		phone.press("settingsAskChannel")
		twice = phone.call("cancelTextInput", menu)
		phone.press("cancelTextInput")
		dcb.button_controller(twice)
		assert phone.data(menu) == main, phone.screen

	tb._with_hosts([tb.HOST_FIXTURE[0]], unreachable=())
	try:
		with Phone() as phone:
			dcb.set_reply_context(ADMIN)
			dcb.send_prune_menu()
			dcb.clear_reply_context()
			menu, first = phone.last, phone.data()
			phone.press(f"prune|confirmPruneImages|{HOST}")
			twice = phone.call(dcb.PREVIOUS_SCREEN, menu)
			phone.press(dcb.PREVIOUS_SCREEN)
			for second in (twice, phone.call(dcb.PREVIOUS_SCREEN, menu)):
				dcb.button_controller(second)
				assert phone.data(menu) == first, phone.screen
	finally:
		tb._restore_hosts()


def test_a_second_tap_on_a_schedule_question_does_not_answer_the_next():
	tb._with_hosts([tb.HOST_FIXTURE[0]], unreachable=())
	try:
		with Phone() as phone:
			dcb.set_reply_context(ADMIN)
			schedules.send_menu()
			dcb.clear_reply_context()
			phone.press("schedAdd")
			phone.type("tarea")
			phone.type("@daily")
			phone.press("schedAnswer|prune")
			assert schedules.load_state(ADMIN)["asking"] == "prune_type"
			twice = phone.call("schedBack", phone.last)
			phone.press("schedBack")
			dcb.button_controller(twice)
			state = schedules.load_state(ADMIN)
			assert state["asking"] == "action" and "cron" in state["task"], state
			phone.press("schedCancel")
	finally:
		tb._restore_hosts()


def test_a_question_that_deletes_is_not_confirmed_by_a_double_tap():
	"""It is painted where the list was: the second tap on a name fell on its "yes"."""
	tb._with_hosts([tb.HOST_FIXTURE[0]], unreachable=())
	ran = []
	undo = _prune_answers(("liberado", "", True))
	try:
		with Phone() as phone:
			dcb.READING_SECONDS = 0.3
			dcb.manager(HOST).prune_images.side_effect = lambda: ran.append(1) or ("liberado", "", True)
			dcb.set_reply_context(ADMIN)
			dcb.send_prune_menu()
			dcb.clear_reply_context()
			phone.press(f"prune|confirmPruneImages|{HOST}")
			phone.press(f"prune|pruneImages|{HOST}")
			assert ran == [] and f"prune|pruneImages|{HOST}" in phone.data(), "sin tiempo de leerlo"
			time.sleep(0.35)
			dcb._left_messages.clear()
			phone.press(f"prune|pruneImages|{HOST}")
			assert ran == [1] and phone.reads() == "liberado", phone.reads()
	finally:
		undo()
		tb._restore_hosts()


def _restarting(restart, status="running"):
	"""_events for a container that `restart(monitor)` restarts, through the real DockerManager."""
	# One whose events never came waits for them a while longer.
	dcb.own_restarts._restarts.clear()
	container = tb._container("nginx", status)
	container.restart.side_effect = lambda **kw: restart(monitor)
	reached = MagicMock(host_id=HOST)
	reached.client.containers.get.return_value = container
	real = dcb.DockerManager.restart_container
	monitor, undo = _events({"restart_container": lambda **kw: real(reached, **kw)})
	return monitor, container, undo


def _restart(phone, later=()):
	dcb.set_reply_context(ADMIN)
	dcb.restart(dcb.make_ref(HOST, "abc12"), "nginx")
	dcb.clear_reply_context()
	for event in later:
		event()
	time.sleep(0.3)
	return [phone.reads(message_id) for message_id in sorted(phone.screen)]


def test_a_restart_is_told_once():
	"""Docker tells it as a stop and a start, and that was two messages for one thing."""
	restarted = plain(text("restarted_container", "nginx"))
	steps = ("kill", "die", "start")
	for events_come in ("during", "after"):
		monitor, container, undo = _restarting(
			lambda monitor: [monitor._handle_event(_event(step)) for step in steps] if events_come == "during" else None)
		try:
			later = [lambda step=step: monitor._handle_event(_event(step)) for step in steps] if events_come == "after" else ()
			for muted in (False, True):
				dcb.is_muted = lambda: muted
				with Phone() as phone:
					assert _restart(phone, later) == [restarted], (events_come, muted, phone.log)
					assert [kind for kind, _ in phone.log] == ["send", "edit"], phone.log
			# To a channel, the line where it was asked for goes.
			dcb.is_muted = lambda: False
			dcb.TELEGRAM_GROUP = "-100"
			with Phone() as phone:
				assert _restart(phone, later) == [restarted], (events_come, phone.log)
				assert sorted(kind for kind, _ in phone.log) == ["delete", "send", "send"], phone.log
			# And one the bot did not do is told as it always was.
			with Phone() as phone:
				for step in steps:
					monitor._handle_event(_event(step))
				assert [phone.reads(message_id) for message_id in sorted(phone.screen)] == [
					plain(text("stopped_container", "nginx")), plain(text("started_container", "nginx"))], phone.screen
		finally:
			undo()


def test_a_restart_gives_the_container_the_time_to_stop_it_asked_for():
	"""The SDK says ten seconds when it is not told, and Docker kills it then."""
	monitor, container, undo = _restarting(lambda monitor: None)
	container.attrs["Config"]["StopTimeout"] = 60
	try:
		with Phone() as phone:
			_restart(phone)
		container.restart.assert_called_once_with(timeout=60)
	finally:
		undo()


def test_a_restart_that_does_not_come_back_says_it_stopped():
	stopped = plain(text("stopped_container", "nginx"))
	failed = plain(text("error_restarting_container", "nginx"))

	def fails(before):
		def restart(monitor):
			for step in before:
				monitor._handle_event(_event(step))
			raise RuntimeError("port is already allocated")
		return restart
	for before, after in ((("kill", "die"), ()), ((), ("kill", "die"))):
		monitor, container, undo = _restarting(fails(before))
		try:
			with Phone() as phone:
				said = _restart(phone, [lambda step=step: monitor._handle_event(_event(step)) for step in after])
				assert sorted(said) == sorted([stopped, failed]), (before, said)
		finally:
			undo()
	# Nothing had stopped: only that it could not.
	monitor, container, undo = _restarting(fails(()))
	try:
		with Phone() as phone:
			assert _restart(phone) == [failed], phone.screen
	finally:
		undo()


def test_what_happens_after_a_restart_is_still_news():
	"""Only its own stop and start are left out, whether it was running before or not."""
	crash = _event("die")
	crash["Actor"]["Attributes"]["exitCode"] = "1"
	for steps in (("kill", "die", "start"), ("start",)):
		def restart(monitor):
			for step in steps:
				monitor._handle_event(_event(step))
			# On its feet for an instant, before the call is even back.
			monitor.restart_loops._killed.clear()
			monitor._handle_event(crash)
		monitor, container, undo = _restarting(restart)
		monitor._last_logs = lambda container_id: None
		try:
			with Phone() as phone:
				said = _restart(phone)
				assert said == [plain(text("restarted_container", "nginx")), CRASHED], (steps, said)
		finally:
			undo()


def test_a_project_that_restarts_says_it_once_for_each_container():
	"""One that was not running just starts, and the monitor says so."""
	tb._with_hosts([tb.HOST_FIXTURE[0]], unreachable=())
	monitor = dcb.DockerEventMonitor(HOST)

	def event(name, action):
		happened = _event(action)
		happened["Actor"]["Attributes"]["name"] = name
		monitor._handle_event(happened)
	web, db, job = tb._container("web", "running"), tb._container("db", "running"), tb._container("job", "exited")
	for container in (web, db):
		container.stop.side_effect = lambda name=container.name, **kw: (event(name, "kill"), event(name, "die"))
	for container in (web, db, job):
		container.start.side_effect = lambda name=container.name: event(name, "start")
	db.start.side_effect = RuntimeError("no space left on device")
	owner = dcb.manager(HOST)
	original = (owner.get_project_info, dcb.is_muted, dcb.TELEGRAM_GROUP)
	owner.get_project_info = lambda name: MagicMock(containers=[web, db, job])
	owner.compose_manager.sort_containers_by_dependencies, sort = (
		lambda containers: list(containers)), owner.compose_manager.sort_containers_by_dependencies
	dcb.TELEGRAM_GROUP = str(ADMIN)
	try:
		for muted in (False, True):
			dcb.is_muted = lambda: muted
			with Phone() as phone:
				dcb.set_reply_context(ADMIN)
				dcb.restart_compose_project("tienda", HOST)
				dcb.clear_reply_context()
				said = [phone.reads(message_id) for message_id in sorted(phone.screen)]
				error = plain(text("error_starting_service", "db"))
				expected = [plain(text("restarted_container", "web")), error, plain(text("stopped_container", "db")),
							plain(text("started_container", "job")),
							plain(text("project_restarted_success", "tienda").replace("✅", "⚠️") + text("project_except", "db"))]
				assert len(said) == (2 if muted else 5), said
				if not muted:
					assert [line.split(" · ")[0] for line in said] == expected, said
	finally:
		owner.get_project_info, dcb.is_muted, dcb.TELEGRAM_GROUP = original
		owner.compose_manager.sort_containers_by_dependencies = sort
		tb._restore_hosts()


def test_the_result_of_a_project_goes_after_the_notices_of_its_containers():
	"""It sums them up: painted on the line above them it read as if they came later."""
	with Phone() as phone:
		dcb.set_reply_context(ADMIN)
		started = dcb._start_progress("deteniendo")
		dcb.send_message(message="web se ha detenido")
		dcb._finish_progress(started, "proyecto detenido")
		assert [phone.reads(message_id) for message_id in sorted(phone.screen)] == ["web se ha detenido", "proyecto detenido"]
		# With nothing in between, on its line.
		started = dcb._start_progress("arrancando")
		dcb._finish_progress(started, "proyecto arrancado")
		dcb.clear_reply_context()
		assert phone.log[-1] == ("edit", started[0].message_id), phone.log


def test_a_list_in_several_messages_is_not_split_around_others():
	long = "\n".join(f"linea {number} " + "x" * 60 for number in range(120))
	for between in (False, True):
		with Phone() as phone:
			dcb.set_reply_context(ADMIN)
			left = dcb.send_message(message="menú").message_id
			if between:
				dcb.send_message(message="un aviso")
			dcb.leave_message(left)
			dcb.send_split_message(long, reply_markup=_keyboard([("x", "cerrar")]))
			dcb.drop_vacant_message()
			dcb.clear_reply_context()
			order = [phone.reads(message_id)[:8] for message_id in sorted(phone.screen)]
			assert order[0].startswith("un aviso" if between else "linea 0"), order
			assert (left in phone.screen) is not between, order


def test_closing_a_command_to_confirm_forgets_it():
	"""It waits on disk, and may carry a password."""
	with Phone() as phone:
		dcb.set_reply_context(ADMIN)
		dcb.confirm_execute_command(dcb.make_ref(HOST, "abc12"), "nginx", "mysql -psecreto")
		dcb.clear_reply_context()
		command_id = next(data for data in phone.data() if data.startswith("exec|")).split("|")[-1]
		assert dcb.load_command_cache(command_id)
		phone.press("cerrar")
		assert dcb.load_command_cache(command_id) is None and not phone.screen


def test_what_is_asked_for_makes_no_sound_and_what_nobody_waits_for_does():
	with Phone() as phone:
		dcb.set_reply_context(ADMIN)
		dcb.send_message(message="lo que has pedido", reply_markup=_keyboard([("cerrar", "cerrar")]))
		dcb.send_message(message="y sin botones")
		dcb.send_failure("pero esto ha fallado")
		dcb.send_message(message="como antes")
		dcb.clear_reply_context()
		dcb.send_message(message="hay una actualización")
		assert phone.sounds() == [("lo que has pedido", False), ("y sin botones", False), ("pero esto ha fallado", True),
									("como antes", False), ("hay una actualización", True)], phone.sounds()


def test_a_container_makes_a_sound_only_when_something_is_wrong():
	monitor, undo = _events({})
	monitor._last_logs = monitor._last_health_output = lambda container_id: None

	def event(action, code="0"):
		happened = _event(action)
		happened["Actor"]["Attributes"]["exitCode"] = code
		return happened
	said = lambda key, *values: plain(text(key, "nginx", *values))
	try:
		for happens, expected in (
				((event("start"),), [(said("started_container"), False)]),
				((event("kill"), event("die", "143")), [(said("stopped_container"), False)]),
				((event("die"),), [(said("container_finished"), False)]),
				((event("die", "1"),), [(CRASHED, True)]),
				((event("oom"), event("die", "137")), [(said("container_oom"), True)]),
				((event("health_status: unhealthy"), event("health_status: healthy")),
					[(said("container_unhealthy"), True), (said("container_healthy_again"), True)])):
			monitor.restart_loops._killed.clear()
			monitor.restart_loops._stops.clear()
			with Phone() as phone:
				for one in happens:
					monitor._handle_event(one)
				assert phone.sounds() == expected, (phone.sounds(), expected)
		# Falling over and over: the loop is told, with a sound.
		with Phone() as phone:
			for _ in range(3):
				monitor._handle_event(event("die", "1"))
			assert phone.sounds()[-1] == (said("restart_loop"), True), phone.sounds()
	finally:
		for timer in monitor.restart_loops._looping.values():
			timer.cancel()
		undo()


def test_an_action_that_fails_makes_a_sound_and_leaves_no_line():
	"""An edit cannot make one. Refusing to touch the bot is an answer, and goes on its line."""
	refused = dcb.get_text("error_can_not_do_that")
	for result, expected in (("no se ha podido", [("no se ha podido", True)]), (refused, [(plain(refused), False)])):
		monitor, undo = _events({"stop_container": lambda **kw: result})
		try:
			with Phone() as phone:
				dcb.set_reply_context(ADMIN)
				dcb.stop(dcb.make_ref(HOST, "abc12"), "nginx")
				dcb.clear_reply_context()
				assert phone.sounds() == expected, phone.sounds()
		finally:
			undo()


def test_a_crash_while_it_is_being_stopped_makes_a_sound():
	"""It took the line of the stop, and an edit is not heard."""
	crash = _event("die")
	crash["Actor"]["Attributes"]["exitCode"] = "1"
	monitor, undo = _events({"stop_container": lambda **kw: monitor._handle_event(crash)})
	monitor._last_logs = lambda container_id: None
	try:
		with Phone() as phone:
			dcb.set_reply_context(ADMIN)
			dcb.stop(dcb.make_ref(HOST, "abc12"), "nginx")
			dcb.clear_reply_context()
			time.sleep(0.3)
			assert phone.sounds() == [(CRASHED, True)], phone.sounds()
	finally:
		undo()


def test_a_scheduled_action_is_heard_only_if_it_fails():
	"""Its line made a sound every time, and was deleted at once."""
	for fails in (False, True):
		def restart(monitor):
			if fails:
				raise RuntimeError("no space left on device")
		monitor, container, undo = _restarting(restart)
		try:
			with Phone() as phone:
				dcb.restart(dcb.make_ref(HOST, "abc12"), "nginx", from_schedule=True)
				time.sleep(0.3)
				key = "error_restarting_container" if fails else "restarted_container"
				assert phone.sounds() == [(plain(text(key, "nginx")), fails)], phone.sounds()
				assert [rang for rang in phone.rang.values()].count(True) == int(fails), phone.rang
		finally:
			undo()


def test_a_command_is_heard_only_if_it_fails():
	original = dcb.manager_for
	owner = MagicMock()
	dcb.manager_for = lambda ref: owner
	try:
		for result, rings in ((("hola", 0), False), (("no existe", 127), True), (("hola", None), False), (RuntimeError("cortado"), True)):
			owner.execute_command.side_effect = [result]
			with Phone() as phone:
				dcb.set_reply_context(ADMIN)
				asked = dcb.send_message(message="¿seguro?", reply_markup=_keyboard([("sí", "x")])).message_id
				dcb.leave_message(asked)
				dcb.execute_command(dcb.make_ref(HOST, "abc12"), "nginx", "echo hola")
				dcb.drop_vacant_message()
				dcb.clear_reply_context()
				time.sleep(0.2)
				assert [rang for _, rang in phone.sounds()] == [rings], (result, phone.sounds())
				assert (asked in phone.screen) is not rings, phone.log
			# Nobody is waiting for a scheduled one: its output is heard, as ever.
			owner.execute_command.side_effect = [result]
			with Phone() as phone:
				dcb.execute_command(dcb.make_ref(HOST, "abc12"), "nginx", "echo hola", True, wait=False)
				time.sleep(0.2)
				assert [rang for _, rang in phone.sounds()] == [True], (result, phone.sounds())
	finally:
		dcb.manager_for = original


def test_an_update_is_heard_only_if_it_fails():
	original = {name: getattr(dcb, name) for name in ("perform_container_update", "runs_latest_image", "is_own_container", "auto_update_offer")}
	dcb.runs_latest_image = lambda ref, name: False
	dcb.is_own_container = lambda *a: False
	dcb.auto_update_offer = lambda ref, name: None
	try:
		for ok in (True, False):
			dcb.perform_container_update = lambda *a, **kw: dcb.UpdateOutcome(ok, "")
			with Phone() as phone:
				dcb.set_reply_context(ADMIN)
				dcb.update_container(dcb.make_ref(HOST, "abc12"), "nginx")
				dcb.clear_reply_context()
				assert [rang for _, rang in phone.sounds()] == [not ok], phone.sounds()
				assert [kind for kind, _ in phone.log] == ["send", "delete", "send"], phone.log
			# On its own nobody asked: the result is heard, and only that.
			with Phone() as phone:
				dcb.update_containers([(dcb.make_ref(HOST, "abc12"), "nginx")], send=dcb.auto_update_send, report_up_to_date=False)
				assert [rang for _, rang in phone.sounds()] == [True] and sum(phone.rang.values()) == 1, (phone.sounds(), phone.rang)
	finally:
		for name, value in original.items():
			setattr(dcb, name, value)


def test_an_automatic_update_opens_its_container_too_but_not_in_a_channel():
	"""Only the ones asked for by hand had the link, though the others land in the same chat."""
	original = {name: getattr(dcb, name) for name in ("perform_container_update", "runs_latest_image", "is_own_container", "notification_channel")}
	dcb.runs_latest_image = lambda ref, name: False
	dcb.is_own_container = lambda *a: False
	web, db = dcb.make_ref(HOST, "abc12"), dcb.make_ref(HOST, "def34")
	try:
		for channel in (None, "-100777"):
			dcb.notification_channel = lambda: channel
			for targets in ([(web, "web")], [(web, "web"), (db, "db")]):
				dcb.perform_container_update = lambda ref, name, **kw: dcb.UpdateOutcome(name == "web", "")
				with Phone() as phone:
					dcb.update_containers(targets, send=dcb.auto_update_send, report_up_to_date=False)
					assert all(name in phone.reads() for _ref, name in targets), phone.reads()
					assert phone.data() == ([] if channel else [f"open|{ref}" for ref, _name in targets]), (channel, phone.data())
	finally:
		for name, value in original.items():
			setattr(dcb, name, value)


def test_the_result_of_an_update_is_a_message_of_its_own():
	"""Painted on the notice it was pressed on, it had the time of that one, days before."""
	original = {name: getattr(dcb, name) for name in ("perform_container_update", "runs_latest_image", "is_own_container", "auto_update_offer")}
	dcb.runs_latest_image = lambda ref, name: False
	dcb.is_own_container = lambda *a: False
	dcb.auto_update_offer = lambda ref, name: _keyboard([("siempre", "autoUpdateOffer|h_local:abc12")])
	ref = dcb.make_ref(HOST, "abc12")
	try:
		for old in (False, True):
			with Phone() as phone:
				seen = []
				dcb.perform_container_update = lambda *a, **kw: seen.append(phone.reads()) or dcb.UpdateOutcome(True, "")
				dcb.send_message(message="hay una nueva", reply_markup=_keyboard([("actualizar", f"confirmUpdate|{ref}")]))
				notice = phone.last
				if old:
					phone.old.add(notice)
				# The question on the notice, and the progress on the question.
				dcb.set_reply_context(ADMIN)
				dcb.note_pressed_message(phone.call(f"confirmUpdate|{ref}", notice).message)
				dcb.leave_message(notice)
				dcb.send_message(message="¿seguro?", reply_markup=dcb.create_confirm_keyboard(f"update|{ref}"))
				dcb.leave_message(notice)
				dcb.update_container(ref, "nginx")
				dcb.clear_reply_context()
				assert seen == [plain(text("updating", "nginx"))], seen
				assert phone.last > notice and phone.reads() == plain(text("updated_one") + " nginx"), phone.screen
				# Its name opens it, to see how it was left.
				assert phone.data() == ["open|h_local:abc12", "autoUpdateOffer|h_local:abc12"], phone.data()
				# The notice goes, or stays as it was when Telegram keeps it.
				assert (notice in phone.screen) is old, phone.screen
				if old:
					assert phone.reads(notice) == "hay una nueva" and phone.data(notice) == [], phone.screen
	finally:
		for name, value in original.items():
			setattr(dcb, name, value)


class _Fleet:
	"""Two hosts with a project and a container of its own each; `down` holds the ones that stopped answering."""

	def __enter__(self):
		tb._with_hosts(tb.HOST_FIXTURE, unreachable=())
		self.down, self._original = set(), (dcb.DockerManager.list_containers, dcb.DockerManager.get_project_info)
		containers = []
		for name, project in (("web", "tienda"), ("db", "tienda"), ("solo", None)):
			container = tb._container(name, "running")
			container.labels = {"com.docker.compose.project": project, "com.docker.compose.service": name} if project else {}
			containers.append(container)

		def list_containers(owner, comando="", **kw):
			if owner.host_id in self.down:
				raise RuntimeError("no route to host")
			return list(containers)
		dcb.DockerManager.list_containers = list_containers
		dcb.DockerManager.get_project_info = lambda owner, name: ComposeProjectInfo(name, containers[:2])
		return self

	def __exit__(self, *exc):
		dcb.DockerManager.list_containers, dcb.DockerManager.get_project_info = self._original
		tb._restore_hosts()


OUT = [dcb.PREVIOUS_SCREEN, "cerrar"]


def test_a_host_that_stops_answering_leaves_a_way_back():
	"""Its answer took the place of the menu, with no button to go back or to close it."""
	silent = plain(text("host_unreachable", "nas", "no route to host"))
	ways = [(lambda action=action: dcb.send_picker(action), f"pickHost|{action}|h_nas") for action in dcb.PICKER_ACTIONS if action != "Run"]
	ways.append((dcb.send_ports_menu, "portsHost|h_nas"))
	for send, data in ways:
		for from_start in (False, True):
			with _Fleet() as fleet, Phone() as phone:
				dcb.set_reply_context(ADMIN)
				if from_start:
					dcb.hand_over_start_menu(ADMIN, "containers")
				send()
				dcb.clear_reply_context()
				hosts = phone.data()
				assert data in hosts, (data, hosts)
				fleet.down.add("h_nas")
				phone.press(data)
				assert phone.reads() == silent and phone.data() == OUT, (data, phone.reads(), phone.data())
				# Back to the choice of host, and to the one that answers again.
				phone.press(dcb.PREVIOUS_SCREEN)
				assert phone.data() == hosts and len(phone.screen) == 1, (data, phone.data())
				fleet.down.clear()
				phone.press(data)
				assert phone.reads() != silent and "cerrar" in phone.data(), (data, phone.reads())


def test_back_from_a_project_whose_host_is_down_says_so():
	"""It did nothing at all: the press was answered, and the project stayed on screen."""
	for action in ("Info", "Stop"):
		with _projects_apart(), _Fleet() as fleet, Phone() as phone:
			dcb.set_reply_context(ADMIN)
			dcb.send_picker(action)
			dcb.clear_reply_context()
			phone.press(f"pickHost|{action}|h_nas")
			level1 = phone.data()
			phone.press(next(data for data in level1 if data.startswith(f"enter{action}Project|")))
			project = phone.data()
			fleet.down.add("h_nas")
			phone.press(f"backTo{action}Level1")
			assert "nas" in phone.reads() and phone.data() == OUT, (action, phone.reads(), phone.data())
			phone.press(dcb.PREVIOUS_SCREEN)
			assert phone.data() == project, (action, phone.data())


def test_the_containers_of_a_silent_host_in_settings_have_a_way_back():
	with _Fleet() as fleet, Phone() as phone:
		dcb.set_reply_context(ADMIN)
		dcb.send_settings_menu(screen="updates")
		dcb.clear_reply_context()
		phone.press(next(data for data in phone.data() if data.startswith("settingsContainers")))
		hosts = phone.data()
		fleet.down.add("h_nas")
		phone.press(next(data for data in hosts if "h_nas" in data))
		assert "nas" in phone.reads() and phone.data() == OUT, (phone.reads(), phone.data())
		phone.press(dcb.PREVIOUS_SCREEN)
		assert phone.data() == hosts, phone.data()


def test_a_port_asked_for_goes_back_to_the_ports():
	original = dcb.port_manager.check_port_availability
	dcb.port_manager.check_port_availability = lambda port, manager=None: (True, "ports_available", None)
	back = ["portsHost|h_nas", "cerrar"]
	try:
		with _Fleet(), Phone() as phone:
			for typed in ("8080", "99999", "ocho"):
				dcb.set_reply_context(ADMIN)
				dcb.show_container_ports("h_nas")
				dcb.clear_reply_context()
				phone.press("checkPort|h_nas", phone.last)
				phone.type(typed)
				assert phone.data() == back, (typed, phone.reads(), phone.data())
			dcb.set_reply_context(ADMIN)
			dcb.show_container_ports("h_nas")
			dcb.clear_reply_context()
	finally:
		dcb.port_manager.check_port_availability = original


def test_a_failure_shows_what_the_log_says_of_it():
	"""It said to look in the bot's log, which is not in the chat."""
	reason = 'Conflict ("driver failed programming external connectivity: port is <already> allocated")'
	container = tb._container("web", "exited")
	container.start.side_effect = RuntimeError(reason)
	reached = MagicMock(host_id=HOST)
	reached.client.containers.get.return_value = container
	real = dcb.DockerManager.start_container
	_monitor, undo = _events({"start_container": lambda **kw: real(reached, **kw)})
	try:
		with Phone() as phone:
			dcb.set_reply_context(ADMIN)
			# What this thread logged before is about something else.
			dcb.error("otra cosa")
			dcb.forget_failures()
			for _ in range(2):
				dcb.run(dcb.make_ref(HOST, "abc12"), "web")
			dcb.clear_reply_context()
			for message_id in phone.screen:
				title, unfolds = phone.screen[message_id]["blocks"]
				assert title["type"] == "heading" and unfolds["type"] == "details", phone.screen
				log = html.unescape(buttons._blocks_text(unfolds))
				assert log.count(reason) == 1 and "otra cosa" not in log, log
	finally:
		undo()


def test_starting_a_paused_container_resumes_it():
	"""Docker refuses to start one, and tells no start when it goes on: the bot says it."""
	resumed = plain(text("resumed_container", "nginx"))
	container = tb._container("nginx", "paused")
	container.start.side_effect = RuntimeError("cannot start a paused container, try unpause instead")
	reached = MagicMock(host_id=HOST)
	reached.client.containers.get.return_value = container
	real = dcb.DockerManager.start_container
	_monitor, undo = _events({"start_container": lambda **kw: real(reached, **kw)})
	try:
		for muted in (False, True):
			dcb.is_muted = lambda: muted
			with Phone() as phone:
				dcb.set_reply_context(ADMIN)
				assert dcb.run(dcb.make_ref(HOST, "abc12"), "nginx") is None
				dcb.clear_reply_context()
				time.sleep(0.3)
				assert phone.sounds() == [(resumed, False)], (muted, phone.sounds())
				assert [kind for kind, _ in phone.log] == ["send", "edit"], phone.log
			# From a task, only where the notifications go, and not while muted.
			with Phone() as phone:
				assert dcb.run(dcb.make_ref(HOST, "abc12"), "nginx", from_schedule=True) is None
				assert phone.sounds() == ([] if muted else [(resumed, False)]), (muted, phone.sounds())
		assert container.unpause.call_count == 4 and not container.start.called
	finally:
		undo()


def test_starting_a_project_resumes_what_is_paused_in_it():
	tb._with_hosts([tb.HOST_FIXTURE[0]], unreachable=())
	web, db = tb._container("web", "paused"), tb._container("db", "exited")
	owner = dcb.manager(HOST)
	original = owner.get_project_info, owner.compose_manager.sort_containers_by_dependencies, dcb.TELEGRAM_GROUP
	owner.get_project_info = lambda name: MagicMock(containers=[web, db])
	owner.compose_manager.sort_containers_by_dependencies = lambda containers: list(containers)
	dcb.TELEGRAM_GROUP = str(ADMIN)
	try:
		with Phone() as phone:
			dcb.set_reply_context(ADMIN)
			dcb.run_compose_project("tienda", HOST)
			dcb.clear_reply_context()
			assert [said for said, _ in phone.sounds()] == [
				plain(text("resumed_container", "web")), plain(text("project_started_success", "tienda"))], phone.sounds()
		web.unpause.assert_called_once_with()
		db.start.assert_called_once_with()
		assert not web.start.called and not db.unpause.called
	finally:
		owner.get_project_info, owner.compose_manager.sort_containers_by_dependencies, dcb.TELEGRAM_GROUP = original
		tb._restore_hosts()


def test_a_batch_says_why_each_one_failed():
	original = {name: getattr(dcb, name) for name in ("perform_container_update", "runs_latest_image", "is_own_container")}
	dcb.runs_latest_image = lambda ref, name: False
	dcb.is_own_container = lambda *a: False

	def update(ref, name, **kw):
		if name == "web":
			return dcb.UpdateOutcome(True, "")
		if name == "vpn":
			return dcb.UpdateOutcome(False, text("error_update_bot_shares_namespace", name))
		dcb.error(f"Could not update container {name}: no space left on device")
		return dcb.UpdateOutcome(False, dcb.failure_text("error_updating_container", name))
	dcb.perform_container_update = update
	try:
		with Phone() as phone:
			dcb.set_reply_context(ADMIN)
			dcb.update_containers([(dcb.make_ref(HOST, "abc12"), name) for name in ("web", "db", "vpn")])
			dcb.clear_reply_context()
			unfolds = {plain(buttons._text_html(block["summary"])): plain(buttons._blocks_text(block))
						for block in phone.screen[phone.last]["blocks"] if block["type"] == "details"}
			assert set(unfolds) == {"📄 db", "📄 vpn"}, unfolds
			assert "no space left on device" in unfolds["📄 db"], unfolds
			assert unfolds["📄 vpn"] == plain(text("error_update_bot_shares_namespace", "vpn").split("\n", 1)[1]), unfolds
	finally:
		for name, value in original.items():
			setattr(dcb, name, value)


def test_a_result_in_a_line_has_no_title():
	"""Its host under it looked like a footnote."""
	monitor, undo = _events({})
	try:
		with Phone() as phone:
			monitor._handle_event(_event("start"))
			assert [block["type"] for block in phone.screen[phone.last]["blocks"]] == ["paragraph"], phone.screen
			assert phone.reads() == plain(text("started_container", "nginx")), phone.screen
	finally:
		undo()


MUTED = plain(text("muted", "\0")).split("\0")[0]


def test_mute_says_until_when_and_gives_the_sound_back():
	"""It took typing a 0."""
	commands = dcb.COMMAND_ACTIONS
	try:
		with Phone() as phone:
			def ask():
				dcb.set_reply_context(ADMIN)
				commands["/mute"](user_id=ADMIN, chat_id=ADMIN)
				dcb.clear_reply_context()
			dcb.unmute()
			ask()
			assert plain(text("mute_ask_minutes")) == phone.reads() and "unmute" not in phone.data(), phone.reads()
			phone.type("90")
			assert dcb.is_muted() and phone.reads().startswith(MUTED) and 89 * 60 < dcb._mute_until() - time.time() <= 90 * 60, phone.reads()
			ask()
			assert "unmute" in phone.data() and phone.styles()[text("button_unmute")] == "success", phone.styles()
			until = plain(text("mute_active", text("time_in", dcb.human_duration(89 * 60))))
			assert until in phone.reads(), (until, phone.reads())
			# Still a question: another number of minutes is an answer.
			phone.type("30")
			assert phone.reads().startswith(MUTED), phone.reads()
			ask()
			phone.press("unmute")
			assert not dcb.is_muted() and phone.reads() == plain(text("unmuted")), phone.reads()
			# And the question is over: what is typed now answers nothing.
			phone.type("15")
			assert not dcb.is_muted()
	finally:
		dcb.unmute()


def test_the_three_values_of_a_container_have_a_color_each():
	"""Telegram has no yellow: what is between on and off is blue."""
	tb._with_hosts([tb.HOST_FIXTURE[0]], unreachable=())
	names = ("todo", "medio", "nada")
	try:
		store.set_container_update_mode(HOST, "todo", "auto")
		store.set_container_update_mode(HOST, "nada", "ignore")
		store.set_container_notification_level(HOST, "medio", "problems")
		store.set_container_notification_level(HOST, "nada", "none")
		for kind in ("updates", "notifications"):
			data = {"host": HOST, "kind": kind, "page": 0, "several_hosts": False, "items": [[name, {}, "x"] for name in names]}
			shown = [button for row in dcb.build_settings_containers_list(data)[1].keyboard for button in row][:3]
			assert [button.style for button in shown] == ["success", "primary", "danger"], (kind, shown)
			assert [button.text.split(" ")[-1] for button in shown] == list(names)
	finally:
		store.forget_host_containers(HOST)
		tb._restore_hosts()


def test_the_hosts_screen_says_what_each_one_has():
	"""And asks nothing of a paused one, which would bring back the wait the pause was for."""
	state, pinged = lambda key: plain(text(f"starting_host_{key}")), dcb.host_registry.status_snapshot
	with _Fleet() as fleet:
		dcb.host_registry.status_snapshot = lambda *a, **kw: {
			host_id: (False, "no route to host") if host_id in fleet.down else answer for host_id, answer in pinged(*a, **kw).items()}
		try:
			for down, paused, nas in ((False, False, [state("up"), plain(text("containers_count", 3))]),
									(True, False, [state("silent"), ""]), (True, True, [state("paused"), ""])):
				fleet.down.clear()
				fleet.down.update(["h_nas"] if down else [])
				dcb.host_registry.set_paused("h_nas", paused)
				with Phone() as phone:
					dcb.set_reply_context(ADMIN)
					dcb.send_settings_menu(screen="hosts")
					dcb.clear_reply_context()
					shown = next(block for block in phone.screen[phone.last]["blocks"] if block["type"] == "table")["cells"]
					rows = [[plain(buttons._text_html(cell.get("text") or "")) for cell in row] for row in shown]
					assert rows == [["casa", state("up"), plain(text("containers_count", 3))], ["nas"] + nas], (down, paused, rows)
					assert not any(cell.get("is_header") for row in shown for cell in row), shown
		finally:
			dcb.host_registry.status_snapshot = pinged


def test_a_project_does_not_say_it_went_well_when_it_did_not():
	said = lambda failed, total: dcb.project_result("project_stopped_success", "me<dia", failed, total)
	good = text("project_stopped_success", "me&lt;dia")
	assert said({}, 3) == good and said([], 0) == good
	assert said({"db": True}, 3) == good.replace("✅", "⚠️") + text("project_except", "<b>db</b>")
	assert said({"db": True, "web": True}, 2) == text("project_all_failed", "me&lt;dia")


def test_a_task_that_failed_shows_why_under_its_details():
	"""Its last run said that the reason was in the bot's log."""
	tb._with_hosts([tb.HOST_FIXTURE[0]], unreachable=())
	container = tb._container("nginx", "exited")
	container.start.side_effect = RuntimeError("port is already <allocated>")
	owner = dcb.manager(HOST)
	owner.client.containers.get = lambda container_id: container
	original = schedules.scheduler._container
	schedules.scheduler._container = lambda task: dcb.make_ref(HOST, "abc12")
	task = dcb.schedule_manager.add({"name": "t", "cron": "@daily", "action": "run", "container": "nginx", "host": HOST})
	try:
		for fails in (True, False):
			container.start.side_effect = RuntimeError("port is already <allocated>") if fails else None
			dcb.forget_failures()
			schedules.scheduler.run_task(task)
			with Phone() as phone:
				dcb.set_reply_context(ADMIN)
				schedules.send_task(task)
				dcb.clear_reply_context()
				unfolds = [plain(buttons._blocks_text(block)) for block in phone.screen[phone.last]["blocks"] if block["type"] == "details"]
				assert len(unfolds) == fails and all("port is already <allocated>" in log for log in unfolds), unfolds
				assert ("❌ " + text("schedule_reason_error") in phone.reads()) is fails, phone.reads()
	finally:
		schedules.scheduler._container = original
		schedules.forget_run(task["id"])
		dcb.schedule_manager.delete(task["id"])
		tb._restore_hosts()


def test_the_colors_of_a_list_are_explained():
	for kind, texts in (("updates", ("button_updates_auto", "button_updates_notify", "button_updates_ignore")),
						("notifications", ("button_notifications_all", "button_notifications_problems", "button_notifications_none"))):
		legend = next(block for block in Rich(buttons.rich_html(dcb._settings_containers_header(kind))).blocks if block["type"] == "list")
		said = [plain(buttons._text_html(item["blocks"][0]["text"])) for item in legend["items"]]
		assert said == [f"{dot} {text(key)}" for dot, key in zip(("🟢", "🔵", "🔴"), texts)], said


def test_a_button_that_copies_is_still_there_when_going_back():
	"""It has nothing to tell the bot, so it is kept with what it copies."""
	image = "ghcr.io/dgongut/algo:1.0"
	with Phone() as phone:
		dcb.set_reply_context(ADMIN)
		dcb.send_message(message="info", reply_markup=InlineKeyboardMarkup(keyboard=[
			[buttons.copy_button("copiar", image)], [buttons.disabled_button("1/3")], [InlineKeyboardButton("cerrar", callback_data="cerrar")]]))
		dcb.clear_reply_context()
		menu, shown = phone.last, phone.screen[phone.last]
		copied = [button["copy_text"]["text"] for block in shown["blocks"] if block["type"] == "buttons" for button in block["buttons"] if "copy_text" in button]
		assert copied == [image], shown
		dcb.set_reply_context(ADMIN)
		dcb.note_pressed_message(phone.call("cerrar", menu).message)
		dcb.leave_message(menu)
		dcb.send_message(message="¿seguro?", reply_markup=dcb.create_confirm_keyboard("update|h_local:abc12"))
		dcb.clear_reply_context()
		phone.press(dcb.PREVIOUS_SCREEN)
		assert phone.screen[menu] == shown, phone.screen[menu]
	# What Telegram would refuse has no button.
	assert buttons.copy_button("x", "") is None and buttons.copy_button("x", "y" * 257) is None


def test_a_compose_is_shown_folded_and_comes_with_its_file():
	compose = "services:\n  web:\n    image: nginx\n    command: a < b\n"
	original = dcb.manager_for
	dcb.manager_for = lambda ref: MagicMock(get_docker_compose=lambda **kw: compose)
	try:
		for refuses in (False, True):
			with Phone(refuses) as phone:
				dcb.set_reply_context(ADMIN)
				dcb.compose(dcb.make_ref(HOST, "abc12"), "web")
				dcb.clear_reply_context()
				if refuses:
					# Without blocks, the file alone, with what it is under it.
					assert phone.screen[phone.last]["document"] == "docker-compose.txt", phone.screen
					assert "<details>" not in phone.screen[phone.last]["text"], phone.screen
					continue
				blocks = phone.screen[phone.last]["blocks"]
				assert [block["type"] for block in blocks] == ["heading", "paragraph", "details", "document", "buttons"], blocks
				assert "".join(blocks[2]["blocks"][0]["text"]) == compose.rstrip("\n") or "".join(blocks[2]["blocks"][0]["text"]) == compose, blocks[2]
				assert len(phone.screen) == 1 and phone.data()[0].startswith("pickFrom|Compose|") and phone.data()[1:] == ["cerrar"], phone.screen
	finally:
		dcb.manager_for = original


def test_a_log_file_has_its_buttons_inside_and_goes_back_to_its_list():
	"""It was a file with a keyboard under it, and only a way to close."""
	original, picker, picked = dcb.manager_for, dcb.send_picker, []
	dcb.manager_for = lambda ref: MagicMock(show_logs_raw=lambda **kw: ("one\ntwo\n", True))
	dcb.send_picker = lambda action, **kw: picked.append((action, dcb.pending_start_origin())) or dcb.send_message(message="lista", reply_markup=_keyboard([("x", "cerrar")]))
	try:
		for refuses in (False, True):
			with Phone(refuses) as phone:
				dcb.set_reply_context(ADMIN)
				dcb.hand_over_start_menu(ADMIN, "containers")
				dcb.log_file(dcb.make_ref(HOST, "abc12"), "web")
				dcb.clear_reply_context()
				shown = phone.screen[phone.last]
				assert len(phone.screen) == 1 and phone.data()[0].startswith("pickFrom|Logfile|") and phone.data()[1:] == ["cerrar"], phone.screen
				if refuses:
					assert shown["document"].startswith("logs_web") and "<h2>" not in shown["text"], shown
				else:
					assert [block["type"] for block in shown["blocks"]] == ["heading", "paragraph", "document", "buttons"], shown
				phone.press(phone.data()[0])
				# Opened from /start, its list still knows the way there.
				assert picked.pop() == ("Logfile", "containers") and len(phone.screen) == 1 and phone.reads() == "lista", phone.screen
	finally:
		dcb.manager_for, dcb.send_picker = original, picker


def test_an_expired_list_can_only_be_closed():
	"""There is no use going back to it."""
	with Phone() as phone:
		dcb.set_reply_context(ADMIN)
		dcb.send_message(message="lista", reply_markup=_keyboard([("todas", "updateSelected|1")], [("x", "cerrar")]))
		dcb.clear_reply_context()
		phone.press("updateSelected|1")
		assert phone.reads() == plain(text("update_list_expired")) and phone.data() == ["cerrar"], (phone.reads(), phone.data())


def test_closing_what_telegram_no_longer_deletes_takes_its_buttons():
	"""Past 48 hours it refuses, and Close did nothing at all."""
	keyboard = _keyboard([("uno", "info|h_local:abc12")], [("cerrar", "cerrar")])
	for started_since, refuses_rich in ((False, False), (True, False), (True, True)):
		with Phone(refuses_rich) as phone:
			dcb.set_reply_context(ADMIN)
			menu = dcb.send_message(message="elige <b>uno</b>", reply_markup=keyboard).message_id
			dcb.clear_reply_context()
			phone.old.add(menu)
			if started_since:
				dcb._shown.clear()
			phone.press("cerrar", menu)
			assert phone.data(menu) == [] and phone.screen[menu]["text"] == "elige <b>uno</b>", phone.screen
			assert len(phone.screen) == 1, phone.screen


def test_a_message_telegram_does_not_hand_over_can_be_closed():
	"""One too old comes without its content, nor the `id` telebot gives the others."""
	with Phone() as phone:
		dcb.set_reply_context(ADMIN)
		menu = dcb.send_message(message="elige", reply_markup=_keyboard([("cerrar", "cerrar")])).message_id
		dcb.clear_reply_context()
		call = phone.call("cerrar", menu)
		call.message = telebot.types.InaccessibleMessage(chat=MagicMock(id=ADMIN, type="private", is_forum=False), message_id=menu, date=0)
		dcb.button_controller(call)
		assert not phone.screen, phone.screen


def test_an_old_message_is_not_left_saying_something_is_being_done():
	"""What was going to be deleted, as "Stopping…", stays: it says how it ended."""
	monitor, undo = _events({"stop_container": lambda **kw: None})
	dcb.TELEGRAM_GROUP = "-100"
	try:
		with Phone() as phone:
			dcb.set_reply_context(ADMIN)
			menu = dcb.send_message(message="elige", reply_markup=_keyboard([("cerrar", "cerrar")])).message_id
			phone.old.add(menu)
			dcb.leave_message(menu)
			dcb.stop(dcb.make_ref(HOST, "abc12"), "nginx")
			dcb.clear_reply_context()
			assert phone.reads(menu) == plain(text("stopping", "nginx")), phone.screen
			time.sleep(0.3)
			assert phone.reads(menu) == plain(text("stopped_container", "nginx")), phone.screen
	finally:
		undo()


def test_going_back_twice_within_a_second_goes_back_twice():
	"""Telegram dates an edit in seconds: two screens painted in the same one are told apart by what they show."""
	tb._with_hosts([tb.HOST_FIXTURE[0]], unreachable=())
	try:
		with Phone() as phone:
			dcb.set_reply_context(ADMIN)
			schedules.send_menu()
			dcb.clear_reply_context()
			phone.press("schedAdd")
			phone.type("tarea")
			phone.type("@daily")
			phone.press("schedAnswer|prune")
			phone.tick = 0
			phone.press("schedBack")
			phone.press("schedBack")
			assert schedules.load_state(ADMIN)["asking"] == "cron", schedules.load_state(ADMIN)
	finally:
		tb._restore_hosts()


def test_a_press_a_host_did_not_answer_can_be_tried_again():
	original = (dcb.name_by_reference, dcb.locate_container_on_host, dcb.logs)
	answers, shown = [(None, "no route to host"), ("abc12", None)], []
	dcb.name_by_reference = lambda ref, since: ("nginx", None)
	dcb.locate_container_on_host = lambda host_id, name: answers.pop(0)
	dcb.logs = lambda ref, name: shown.append(name)
	data = f"logs|{dcb.make_ref(HOST, 'abc12')}"
	try:
		with Phone() as phone:
			dcb.set_reply_context(ADMIN)
			dcb.send_message(message="elige", reply_markup=_keyboard([("nginx", data)]))
			dcb.clear_reply_context()
			menu = phone.last
			phone.press(data, menu)
			assert shown == [] and data in phone.data(menu)
			phone.press(data, menu)
			assert shown == ["nginx"], phone.log
	finally:
		dcb.name_by_reference, dcb.locate_container_on_host, dcb.logs = original


def test_a_notice_goes_to_its_topic_and_not_to_the_one_the_button_was_in():
	"""The line of the action was looked for by its chat, and the notice was painted on it in whatever topic it was."""
	original, group = (dcb.TELEGRAM_GROUP, dcb.TELEGRAM_THREAD), -100500
	dcb.TELEGRAM_GROUP, dcb.TELEGRAM_THREAD = str(group), 5
	try:
		for topic, taken in ((77, False), (5, True)):
			sent = MagicMock()
			sent.chat.id = group
			dcb.set_reply_context(group, topic)
			dcb.action_lines.put(HOST, "web", sent)
			assert dcb.notice_place() == (str(group), 5)
			assert (dcb.action_lines.take(HOST, "web", dcb.notice_place()) is sent) == taken, topic
			# Whoever the action answers itself has theirs, wherever it is.
			assert (dcb.action_lines.take(HOST, "web") is sent) != taken, topic
			with dcb.outside_of_the_answer():
				assert dcb.get_reply_thread_id(group) == 5
			assert dcb.get_reply_thread_id(group) == topic
	finally:
		dcb.clear_reply_context()
		dcb.TELEGRAM_GROUP, dcb.TELEGRAM_THREAD = original


def test_a_host_that_does_not_answer_keeps_the_way_back_to_start():
	with _Fleet() as fleet, Phone() as phone:
		dcb.set_reply_context(ADMIN)
		menu = dcb.send_message(message="hosts", reply_markup=_keyboard([("nas", "pickHost|Info|h_nas")], [("x", "cerrar")])).message_id
		dcb.clear_reply_context()
		dcb.set_start_origin(ADMIN, menu, "containers")
		fleet.down.add("h_nas")
		phone.press("pickHost|Info|h_nas", menu)
		assert phone.data() == OUT and dcb.start_origin(ADMIN, phone.last) == "containers", phone.data()
		phone.press(dcb.PREVIOUS_SCREEN)
		assert "startCategory|containers" in phone.data() and dcb.start_origin(ADMIN, phone.last) == "containers", phone.data()


def test_a_container_that_cannot_be_recreated_leaves_its_log_to_who_says_so():
	owner = dcb.DockerManager.__new__(dcb.DockerManager)
	owner.host_id, owner.update_client = HOST, MagicMock(side_effect=RuntimeError("no such container"))
	dcb.forget_failures()
	assert owner.recreate_with_overrides("abc", "qbittorrent", {}) == text("error_updating_container", "qbittorrent")
	assert "no such container" in dcb.failure_text("error_recreating_namespace_dependent", "qbittorrent")


def test_a_button_of_another_chat_does_not_drop_a_question():
	"""The private chat and the group number their messages apart, and both can have a 120."""
	dcb.set_reply_context(ADMIN)
	try:
		dcb.save_command_request_state(ADMIN, "h_local:abc12", "web", 120)
		dcb.drop_typed_questions(ADMIN, 120, -100500)
		assert dcb.load_command_request_state(ADMIN)
		dcb.drop_typed_questions(ADMIN, 120, ADMIN)
		assert not dcb.load_command_request_state(ADMIN)
	finally:
		dcb.clear_command_request_state(ADMIN)
		dcb.clear_reply_context()


def test_a_host_slow_to_list_its_containers_is_not_down():
	original = dcb.hosts_with_containers, dcb.host_registry.status_snapshot
	local, slow, down = ({"id": name, "alias": name} for name in ("h_local", "h_slow", "h_down"))
	dcb.hosts_with_containers = lambda **kw: [(local, None, ["a", "b"])]
	dcb.host_registry.status_snapshot = lambda *a, **kw: {"h_local": (True, ""), "h_slow": (True, ""), "h_down": (False, "x")}
	try:
		totals = dcb.containers_by_host()
		assert totals == {"h_local": 2, "h_slow": None}, totals
		rows = dcb.hosts_table([local, slow, down], totals).split("\n")[1:-1]
		assert [text("starting_host_silent") in row for row in rows] == [False, False, True], rows
		assert text("starting_host_up") in rows[1] and text("containers_count", 2) in rows[0], rows
	finally:
		dcb.hosts_with_containers, dcb.host_registry.status_snapshot = original


def _ordered(typed):
	message = MagicMock(text=typed, message_id=5, id=5, message_thread_id=None, reply_to_message=None)
	message.from_user.id, message.from_user.username = ADMIN, "test"
	message.chat.id, message.chat.type, message.chat.is_forum = ADMIN, "private", False
	dcb.command_controller(message)


def test_a_port_is_put_down_to_whoever_publishes_it():
	"""One on the host's network sees every port of the machine, and was named for another's."""
	on_host = MagicMock(status="running", attrs={"HostConfig": {"NetworkMode": "host"}})
	on_host.name = "tailscale"
	on_host.exec_run.return_value = MagicMock(exit_code=0, output=b'tcp LISTEN 0.0.0.0:8080 users:(("tailscaled",pid=1,fd=9))')
	web = MagicMock(status="running", attrs={"HostConfig": {"NetworkMode": "bridge", "PortBindings": {"80/tcp": [{"HostPort": "8080"}]}}})
	web.name = "web"
	owner = MagicMock(list_containers=lambda **kw: [on_host, web])
	assert dcb.port_manager.check_port_availability(8080, manager=owner)[2] is web
	assert dcb.port_manager.check_port_availability(9999, manager=owner)[2] is on_host
	# Without a process of its own behind, it is of the machine: its ssh, say.
	for seen in (b"tcp LISTEN 0.0.0.0:22", b"tcp 0 0 0.0.0.0:22 0.0.0.0:* LISTEN -"):
		on_host.exec_run.return_value = MagicMock(exit_code=0, output=seen)
		assert dcb.port_manager.check_port_availability(22, manager=owner) == (False, "ports_used_on_host", None)
	# One Docker chose is only in what the container has while it is up.
	web.attrs["HostConfig"]["PortBindings"] = {"80/tcp": [{"HostIp": "", "HostPort": ""}]}
	web.attrs["NetworkSettings"] = {"Ports": {"80/tcp": [{"HostIp": "0.0.0.0", "HostPort": "32768"}], "443/tcp": None}}
	assert dcb.port_manager.check_port_availability(32768, manager=owner)[2] is web
	assert dcb.port_manager.get_container_ports(web) == ([("32768", "80/tcp")], False)
	web.attrs["NetworkSettings"] = {"Ports": {}}
	assert dcb.port_manager.get_container_ports(web) == ([], False)


def test_why_a_host_does_not_answer_is_said_without_class_names():
	reason = dcb.host_registry.plain_reason
	wrapped = ("Error while fetching server API version: HTTPConnectionPool(host='127.0.0.1', port=1): Max retries exceeded with url: /version "
				"(Caused by NewConnectionError(\"HTTPConnection(host='127.0.0.1', port=1): Failed to establish a new connection: [Errno 111] Connection refused\"))")
	assert reason(wrapped) == "Connection refused"
	assert reason("('Connection aborted.', PermissionError(13, 'Permission denied'))") == "Permission denied"
	assert reason("[Errno -2] Name does not resolve") == "Name does not resolve"
	down = dcb.host_registry.HostUnavailable("h_nas", wrapped)
	assert down.reason == "Connection refused" and "HTTPConnectionPool" in str(down), "entero en el log"
	assert isinstance(dcb.host_registry.HostUnavailable("h_nas", dcb.host_registry.NoAnswer(5)).reason, dcb.host_registry.NoAnswer)
	assert reason("invalid TLS configuration: no cert") == "invalid TLS configuration: no cert" and reason("") == ""


def test_stopping_what_is_stopped_gets_an_answer():
	"""Docker does nothing and tells nobody, and the "stopping" line just went away."""
	original = dcb.manager_for, dcb.is_own_container
	dcb.is_own_container = lambda *a: False
	try:
		for action, status, key in ((dcb.stop, "exited", "already_stopped"), (dcb.run, "running", "already_running")):
			owner = dcb.DockerManager.__new__(dcb.DockerManager)
			owner.host_id, owner.client = HOST, MagicMock()
			container = owner.client.containers.get.return_value
			container.status, container.labels = status, {}
			dcb.manager_for = lambda ref: owner
			with Phone() as phone:
				dcb.set_reply_context(ADMIN)
				assert action("h_local:abc12", "web") is None
				dcb.clear_reply_context()
				assert len(phone.screen) == 1 and phone.reads().endswith(plain(text(key, "web"))), phone.screen
			assert not container.start.called and not container.stop.called
	finally:
		dcb.manager_for, dcb.is_own_container = original


def test_a_name_that_is_not_there_is_said_on_the_list():
	"""It opened the list with no word about it, as if nothing had been typed."""
	with _Fleet() as fleet, Phone() as phone:
		_ordered("/logs noex<iste")
		assert plain(text("container_not_found", "noex&lt;iste")) in phone.reads() and len(phone.screen) == 1, phone.reads()
		phone.screen.clear()
		_ordered("/logs")
		assert "noex" not in phone.reads()


def test_a_name_is_found_as_a_phone_writes_it_and_by_its_service():
	container = tb._container("tienda-app-1", "running")
	container.labels = {"com.docker.compose.service": "app"}
	other = tb._container("Web", "running")
	other.labels = {}
	original = dcb.hosts_with_containers, dcb.unreachable_hosts
	dcb.unreachable_hosts = lambda sections: []
	try:
		dcb.hosts_with_containers = lambda *a, **kw: [({"id": HOST, "alias": "casa"}, None, [container, other])]
		assert [dcb.resolve_container_argument(typed)[1] for typed in ("App", "web", "Web", "TIENDA-APP-1")] == ["tienda-app-1", "Web", "Web", "tienda-app-1"]
		# Two of them, and it is not for the bot to choose.
		twin = tb._container("otra-app-1", "running")
		twin.labels = {"com.docker.compose.service": "app"}
		dcb.hosts_with_containers = lambda *a, **kw: [({"id": HOST, "alias": "casa"}, None, [container, twin])]
		assert dcb.resolve_container_argument("app") == (None, "app", [])
	finally:
		dcb.hosts_with_containers, dcb.unreachable_hosts = original


def test_nobody_answering_is_not_nothing_to_do():
	"""With Docker down, everything was "up to date" and there was nothing to start."""
	original = dcb.hosts_with_containers, dcb.host_registry.status_snapshot, dcb.host_registry.host_status
	dcb.hosts_with_containers = lambda *a, **kw: []
	dcb.host_registry.status_snapshot = lambda *a, **kw: {entry["id"]: (False, "Connection refused") for entry in dcb.host_registry.hosts()}
	dcb.host_registry.host_status = lambda host_id: (False, "Connection refused")
	try:
		for hosts in (tb.HOST_FIXTURE[:1], tb.HOST_FIXTURE):
			tb._with_hosts(hosts, unreachable=())
			for command, key in (("/updateall", "already_updated_all"), ("/run", "no_containers_to_start")):
				with Phone() as phone:
					_ordered(command)
					assert plain(text(key)) not in phone.reads(), phone.reads()
					assert (("Connection refused" in phone.reads()) if len(hosts) == 1 else plain(text("starting_host_silent")) in phone.reads()), phone.reads()
	finally:
		dcb.hosts_with_containers, dcb.host_registry.status_snapshot, dcb.host_registry.host_status = original
		tb._restore_hosts()


def test_a_command_for_a_stopped_container_is_not_asked_for():
	"""It was, to answer with Docker's 409 once written."""
	original = dcb._status_now
	try:
		for status, button in (("exited", "button_start"), ("paused", "button_logs_resume")):
			dcb._status_now = lambda ref: status
			with Phone() as phone:
				dcb.set_reply_context(ADMIN)
				dcb.ask_command(ADMIN, "h_local:abc12", "web")
				dcb.clear_reply_context()
				assert phone.data()[0] == "run|h_local:abc12" and phone.labels()[0] == text(button), phone.labels()
				assert not dcb.load_command_request_state(ADMIN)
	finally:
		dcb._status_now = original


def test_a_paused_container_can_be_resumed_from_its_info():
	ref = "h_local:abc12"
	assert harness.keyboard_labels(dcb.info_markup(ref, False, "button_logs_resume", None))[0] == text("button_logs_resume")
	assert harness.keyboard_labels(dcb.info_markup(ref, False, True, None))[0] == text("button_start")
	assert [dcb.START_BUTTONS.get(status, status in ("exited", "dead", "created")) for status in ("paused", "exited", "running")] == ["button_logs_resume", True, False]


def test_a_wrong_number_is_asked_again():
	with Phone() as phone:
		dcb.set_reply_context(ADMIN)
		dcb.ask_mute(ADMIN)
		dcb.clear_reply_context()
		phone.type("hola")
		assert plain(text("error_use_mute_command", dcb.MUTE_MAX_MINUTES)) in phone.reads() and dcb.load_text_input_state(ADMIN), phone.reads()
		phone.type("100000")
		assert dcb.load_text_input_state(ADMIN) and len(phone.screen) == 1 and not dcb.is_muted()
	with Phone() as phone:
		dcb.set_reply_context(ADMIN)
		dcb.ask_port_to_check(ADMIN, HOST)
		dcb.clear_reply_context()
		for typed in ("hola", "0", "70000", "²"):
			phone.type(typed)
			assert plain(text("ports_invalid_number")) in phone.reads() and dcb.load_port_check_request_state(ADMIN), (typed, phone.reads())


def test_an_empty_log_is_not_a_failure():
	"""Telegram refuses an empty file, and it was told as an error reading the log."""
	original = dcb.manager_for
	dcb.manager_for = lambda ref: MagicMock(show_logs_raw=lambda **kw: ("\n", False))
	try:
		with Phone() as phone:
			dcb.set_reply_context(ADMIN)
			dcb.log_file("h_local:abc12", "web")
			dcb.clear_reply_context()
			assert plain(text("logs_empty")) in phone.reads() and phone.data()[0].startswith("pickFrom|Logfile|") and phone.data()[1:] == ["cerrar"], phone.screen
	finally:
		dcb.manager_for = original


def test_paused_containers_are_counted():
	"""/list left them out of both counts, and /start called them stopped."""
	containers = [tb._container(name, status) for name, status in (("a", "running"), ("b", "exited"), ("c", "created"), ("d", "paused"))]
	assert [how_many for _what, how_many, _action in dcb.state_counts(containers)] == [1, 2, 1]
	assert len(dcb.state_counts(containers[:2])) == 2


def test_an_empty_schedule_offers_nothing_to_edit():
	with Phone() as phone:
		dcb.set_reply_context(ADMIN)
		schedules.send_menu()
		dcb.clear_reply_context()
		assert "schedAdd" in phone.data() and not any(data.startswith("schedPick") for data in phone.data()), phone.data()


def test_a_project_says_its_host_and_what_for():
	with _Fleet() as fleet, Phone() as phone:
		_ordered("/stop")
		with _projects_apart():
			phone.press("pickHost|Stop|h_nas")
			phone.press(next(data for data in phone.data() if data.startswith("enterStopProject")))
		assert phone.reads().startswith(plain(text("start_cmd_stop"))) and "nas" in phone.reads(), phone.reads()


def test_the_log_of_a_crash_is_only_of_that_run():
	"""With the lines of the runs before it, the same error was read twice."""
	monitor = dcb.DockerEventMonitor(HOST)
	for state, since in (({"Running": False, "StartedAt": "2026-12-25T10:00:00.5Z"}, True), ({"Running": True, "StartedAt": "2026-12-25T10:00:00Z"}, False),
						({"Running": False, "StartedAt": "0001-01-01T00:00:00Z"}, False), ({}, False)):
		container = MagicMock(attrs={"State": state})
		container.logs.return_value = b"boom"
		monitor._inspect = lambda container_id: container
		assert "boom" in monitor._last_logs("abc")
		asked = container.logs.call_args.kwargs
		assert ("since" in asked) == since, state
		if since:
			# Up to Docker 26 the start is noted after the first lines: one that
			# fails at once was announced without its log.
			early = datetime.fromisoformat("2026-12-25T10:00:00.500+00:00").timestamp() - asked["since"]
			assert 0.1 < early < 1, early


def test_dependents_that_did_not_come_back_are_named():
	"""It said that all of them had restarted, whatever had happened."""
	told, quiet = [], []
	good, bad = tb._container("app", "running"), tb._container("worker", "running")
	for container in (good, bad):
		container.labels = {"com.docker.compose.service": container.name}
	bad.start.side_effect = RuntimeError("no")
	original = dcb.update_notify, dcb.through
	dcb.update_notify, dcb.through = (lambda host_id, chat: told.append), (lambda client, container: container)
	try:
		dcb._restart_dependents(MagicMock(host_id=HOST), [good, bad], "db", None, None, quiet.append)
	finally:
		dcb.update_notify, dcb.through = original
	assert len(told) == 1 and told[0].startswith("⚠️") and "worker" in told[0] and "app" not in told[0], told
	assert not any(said.startswith("✅") for said in quiet), quiet


# ----------------------------------------------------------------------------
# What can be done from a message about a container
# ----------------------------------------------------------------------------

def _info_owner(status="running", own=False):
	"""A manager whose /info says `status`, and changes it as it is acted on."""
	state = {"status": status}
	gathered = lambda: {"name": "web", "status": state["status"], "own": own, "image": "nginx:alpine", "update_mode": None, "update_mode_label": None}
	owner = MagicMock(host_id=HOST)
	owner.show_logs.side_effect = lambda **kw: "<pre>log</pre>"
	owner.get_info.side_effect = lambda **kw: (f"<h2>web</h2>\n{state['status']}", False, state["status"] == "exited", gathered())
	for method, after in (("start_container", "running"), ("stop_container", "exited"), ("restart_container", "running")):
		getattr(owner, method).side_effect = lambda after=after, **kw: state.update(status=after)
	return owner


def test_info_offers_what_its_container_can_do():
	ref = f"{HOST}:abc12"
	offered = lambda status, own=False: harness.keyboard_callbacks(dcb.info_markup(ref, False, False, None, status=status, own=own))[:-2]
	assert offered("running") == [f"act|stop|{ref}", f"act|restart|{ref}", f"infoLogs|{ref}"]
	assert offered("exited") == offered("created") == offered("paused") == [f"act|run|{ref}", f"infoLogs|{ref}"]
	assert harness.keyboard_labels(dcb.info_markup(ref, False, False, None, status="paused"))[0] == text("button_logs_resume")
	assert offered("running", own=True) == [f"infoLogs|{ref}"], "el propio bot no se para a sí mismo"


def test_acting_from_info_leaves_it_there_as_it_is_afterwards():
	original = dcb.manager_for, dcb.name_by_reference, dcb.locate_container_on_host
	owner = _info_owner()
	dcb.manager_for = lambda ref: owner
	dcb.locate_container_on_host = lambda host_id, name: ("abc12", None)
	ref = f"{HOST}:abc12"
	try:
		with Phone() as phone:
			dcb.set_reply_context(ADMIN)
			dcb.info(ref, "web")
			dcb.clear_reply_context()
			screen = phone.last
			phone.press(f"act|stop|{ref}")
			assert owner.stop_container.call_count == 1 and f"act|run|{ref}" in phone.data(screen), phone.data(screen)
			assert "exited" in phone.reads(screen) and len(phone.screen) == 2, "lo hecho se dice debajo"
			phone.press(f"act|run|{ref}", screen)
			assert f"act|stop|{ref}" in phone.data(screen) and owner.start_container.call_count == 1
			phone.press(f"act|restart|{ref}", screen)
			assert owner.restart_container.call_count == 1

			# Its log goes on it, and Back returns to it, paused or not.
			phone.press(f"infoLogs|{ref}", screen)
			assert f"info|{ref}" in phone.data(screen) and f"act|stop|{ref}" not in phone.data(screen), phone.data(screen)
			dcb.log_followers.rest(ref, "web", ADMIN, screen, "log", datetime.now())
			assert f"info|{ref}" in phone.data(screen), phone.data(screen)
			phone.press(f"info|{ref}", screen)
			assert f"act|stop|{ref}" in phone.data(screen)
			# A log picked from its list goes back to the list, also there.
			dcb.set_reply_context(ADMIN)
			dcb.leave_message(screen)
			dcb.logs(ref, "web")
			dcb.clear_reply_context()
			assert f"pickFrom|Logs|{ref}" in phone.data(screen), phone.data(screen)
	finally:
		dcb.manager_for, dcb.name_by_reference, dcb.locate_container_on_host = original


def test_a_failure_offers_its_log_and_what_would_help():
	monitor, undo = _events({})
	monitor._last_logs = monitor._last_health_output = lambda container_id: None
	crash, channel = _event("die"), dcb.notification_channel
	crash["Actor"]["Attributes"]["exitCode"] = "1"
	verbs = lambda phone: [data.rsplit("|", 1)[0] for data in phone.data()]
	try:
		with Phone() as phone:
			monitor._handle_event(crash)
			assert verbs(phone) == ["open", "noticeLogs", "act|run"], phone.data()
			monitor._handle_event(_event("health_status: unhealthy"))
			assert verbs(phone) == ["open", "noticeLogs", "act|restart"], phone.data()
			monitor._handle_event(_event("health_status: healthy"))
			assert verbs(phone) == ["open"], "se ha recuperado: no hay nada que hacer"
			monitor._handle_event(_event("start"))
			assert verbs(phone) == ["open"], phone.data()
			# Three in a row: a loop, which is stopped.
			for _ in range(3):
				monitor._handle_event(crash)
			assert text("restart_loop", "nginx").split("\n")[0].replace("<h2>", "").replace("</h2>", "") in phone.reads(), phone.reads()
			assert verbs(phone) == ["open", "noticeLogs", "act|stop"], phone.data()
		# The bot takes no press in a channel, so it offers none.
		dcb.notification_channel = lambda: "-100123"
		with Phone() as phone:
			for action in ("health_status: unhealthy", "health_status: healthy", "start"):
				monitor._handle_event(_event(action))
				assert "nginx" in phone.reads() and phone.data() == [], (action, phone.data())
			assert monitor._offer("abc12", "nginx", "run") == {}
	finally:
		dcb.notification_channel = channel
		undo()


def test_the_log_from_a_notice_leaves_the_notice():
	original = dcb.manager_for, dcb.locate_container_on_host
	dcb.manager_for = lambda ref: MagicMock(show_logs=lambda **kw: "<pre>log</pre>")
	dcb.locate_container_on_host = lambda host_id, name: ("abc12", None)
	try:
		with Phone() as phone:
			ref = f"{HOST}:abc12"
			dcb.set_reply_context(ADMIN)
			notice = dcb.send_message(message="<h2>web ha fallado</h2>", reply_markup=_keyboard([("Logs", f"noticeLogs|{ref}")])).message_id
			dcb.save_container_refs(ADMIN, notice, [(ref, "web")])
			dcb.clear_reply_context()
			phone.press(f"noticeLogs|{ref}", notice)
			assert "ha fallado" in phone.reads(notice) and "log" in phone.reads() and phone.last != notice, phone.screen
			# Its Back opened the list of /logs, which nobody had been to.
			assert phone.data()[-1] == "cerrar" and not any(data.startswith("pickFrom") for data in phone.data()), phone.data()
	finally:
		dcb.manager_for, dcb.locate_container_on_host = original


# ----------------------------------------------------------------------------
# Without typing
# ----------------------------------------------------------------------------

def test_mute_is_a_tap():
	muted = lambda: dcb._mute_until() - time.time()
	try:
		for value, seconds in (("15", 900), ("60", 3600), ("480", 28800)):
			with Phone() as phone:
				dcb.set_reply_context(ADMIN)
				dcb.ask_mute(ADMIN)
				dcb.clear_reply_context()
				phone.press(f"muteFor|{value}")
				assert abs(muted() - seconds) < 5 and phone.reads().startswith(MUTED) and len(phone.screen) == 1, phone.reads()
				assert not dcb.load_text_input_state(ADMIN), "lo siguiente que escriba no es una respuesta"
		for now, hours in ((datetime(2026, 12, 25, 23, 0), 9), (datetime(2026, 12, 26, 2, 0), 6), (datetime(2026, 12, 26, 8, 0), 24)):
			assert dcb.mute_for(dcb.MUTE_UNTIL, now) and abs(muted() - hours * 3600) < 5, (now, muted())
		dcb.unmute()
		assert not dcb.mute_for("999999") and not dcb.mute_for(None) and not dcb.is_muted()
	finally:
		dcb.unmute()


def test_a_task_is_timed_without_knowing_cron():
	from croniter import croniter
	picked = (
		(["hour"], "0 * * * *"), (["boot"], "@reboot"), (["day", "h3"], "0 3 * * *"), (["week", "d1", "h22"], "0 22 * * 1"),
		(["week", "d0", "h0"], "0 0 * * 0"), (["month", "d28", "h6"], "0 6 28 * *"))
	for taps, cron in picked:
		with Phone() as phone:
			dcb.set_reply_context(ADMIN)
			schedules.start(ADMIN, {"task": {"name": "x", "action": "mute", "minutes": 5}, "asking": None})
			dcb.clear_reply_context()
			for tap in taps:
				phone.press(f"schedWhen|{tap}")
				assert len(phone.screen) == 1
			state = schedules.load_state(ADMIN)
			assert state["task"]["cron"] == cron and "when" not in state, (taps, state)
	# What the buttons say is when it runs.
	monday = croniter("0 22 * * 1", datetime(2026, 12, 25)).get_next(datetime)
	assert (monday.weekday(), monday.hour) == (0, 22) and text("weekday_1") in formatting.describe_cron("0 22 * * 1")


def test_picking_when_goes_back_a_step_and_takes_a_typed_time():
	with Phone() as phone:
		dcb.set_reply_context(ADMIN)
		schedules.start(ADMIN, {"task": {"name": "x", "action": "mute", "minutes": 5}, "asking": None})
		dcb.clear_reply_context()
		phone.press("schedWhen|week")
		assert "schedWhen|d1" in phone.data() and "schedWhen|h3" not in phone.data()
		phone.press("schedWhen|d5")
		assert "schedWhen|h3" in phone.data()
		phone.press("schedBack")
		assert "schedWhen|d5" in phone.data()
		phone.press("schedBack")
		assert "schedWhen|week" in phone.data()
		phone.press("schedWhen|month")
		phone.press("schedWhen|d15")
		phone.type("25:00")
		assert text("schedule_invalid_cron") in phone.reads() and "schedWhen|h3" in phone.data(), phone.reads()
		phone.type("8:30")
		assert schedules.load_state(ADMIN)["task"]["cron"] == "30 8 15 * *"
	for typed, steps, cron in (("8:30", None, "30 8 * * *"), ("23:59", ["week", "d0"], "59 23 * * 0"), ("*/5 * * * *", ["day"], "*/5 * * * *"), ("8:30", ["week"], "8:30")):
		assert schedules.typed_when(typed, {"when": steps}) == cron, typed
	schedules.forget_state(ADMIN)


def test_a_cron_is_read_in_words():
	said = formatting.describe_cron
	assert said("0 3 * * *") == said("00 03 * * *") == text("cron_daily", "03:00") and said("@daily") == text("cron_daily", "00:00")
	assert said("30 8 1 * *") == text("cron_monthly", 1, "08:30") and said("0 0 * * 7") == said("@weekly") == text("cron_weekly", text("weekday_0"), "00:00")
	assert said("*/15 * * * *") == text("cron_minutes", 15) and said("0 */6 * * *") == text("cron_hours", 6) and said("5 * * * *") == text("cron_hourly", 5)
	assert said("@hourly") == said("0 * * * *") and said("0 * * * *").casefold() == text("schedule_every_hour").casefold()
	# Not said rather than said wrong: every seven minutes is not what this one is.
	for other in ("*/7 * * * *", "0 */5 * * *", "0 3 * * 1-5", "0 3 1 1 *", "0 3 1 * 1", "0 3,4 * * *", "* * * * *", "*/1 * * * *", "@reboot", "@yearly", "", None):
		assert said(other) is None, other


# ----------------------------------------------------------------------------
# Before deleting, and the tags
# ----------------------------------------------------------------------------

def test_a_prune_says_what_it_would_delete():
	tb._with_hosts([tb.HOST_FIXTURE[0]], unreachable=())
	undo = _prune_answers(("liberado", "", True))
	owner = dcb.manager(HOST)
	names = [f"contenedor-{number}" for number in range(20)]
	try:
		for unused, there, offered in ((dcb.Unused(names[:2], 2), ["contenedor-1", text("prune_total", 2)], True),
								(dcb.Unused(names, 20, 2048), ["contenedor-14", text("info_more", 5), text("prune_total_size", 20, "2.0 KiB")], True),
								(dcb.Unused([], 7), [text("prune_total", 7)], True),
								(dcb.Unused([], 0), [text("prune_nothing", text("button_images"))], False)):
			owner.prune_preview.return_value = unused
			with Phone() as phone:
				dcb.set_reply_context(ADMIN)
				dcb.send_prune_menu()
				dcb.clear_reply_context()
				phone.press(f"prune|confirmPruneImages|{HOST}")
				assert all(plain(said) in phone.reads() for said in there) and "contenedor-15" not in phone.reads(), phone.reads()
				assert (f"prune|pruneImages|{HOST}" in phone.data()) == offered and dcb.PREVIOUS_SCREEN in phone.data(), phone.data()
	finally:
		undo()
		tb._restore_hosts()


def test_only_what_docker_would_prune_is_named():
	owner = dcb.DockerManager.__new__(dcb.DockerManager)
	api = MagicMock(_version="1.51")
	owner.client = MagicMock(api=api)
	anonymous = {"com.docker.volume.anonymous": ""}
	volumes = [("datos", None, "local", None), ("a" * 64, anonymous, "local", None),
				# Docker leaves these alone, with a name or without it.
				("peliculas", None, "local", {"type": "nfs", "o": "addr=nas"}), ("b" * 64, anonymous, "local", {"type": "tmpfs"}), ("nube", None, "rclone", None)]
	api.volumes.return_value = {"Volumes": [dict(zip(("Name", "Labels", "Driver", "Options"), volume)) for volume in volumes]}
	assert owner._unused_volumes(api) == dcb.Unused([], 1)
	api._version = "1.41"
	assert owner._unused_volumes(api) == dcb.Unused(["datos", "a" * 64], 2), "antes se llevaba también los que tienen nombre"
	assert owner._unused_builds(api) is None
	# Docker 28 lists as unused a network that has a container.
	api.networks.return_value = [{"Name": "libre"}, {"Name": "usada"}]
	api.containers.return_value = [{"Names": ["/web"], "State": "running", "ImageID": "sha256:1", "NetworkSettings": {"Networks": {"usada": {}}}},
									{"Names": ["/viejo"], "State": "exited", "ImageID": "sha256:2", "NetworkSettings": {"Networks": {"libre": {}}}}]
	assert owner._unused_networks(api).names == ["libre"]
	assert owner._unused_containers(api) == dcb.Unused(["viejo"], 1)
	api.images.return_value = [{"Id": "sha256:1", "Size": 5, "RepoTags": ["a"]}, {"Id": "sha256:" + "3" * 64, "Size": 1024, "RepoTags": ["<none>:<none>"]}, {"Id": "sha256:4", "Size": 2048, "RepoTags": None}]
	unused = owner._unused_images(api)
	assert unused.count == 2 and unused.size == 3072 and "333333333333" in unused.names[1], unused


def test_the_tags_like_the_one_in_use_go_first():
	tags = ["latest", "alpine", "8.6.10-alpine3.23", "8.12.2-alpine", "8.12.2-alpine3.23", "8.10.5-alpine", "8.12-alpine", "8-alpine", "8.12.2-trixie", "8.12.2", "8"]
	assert dcb.tags_like(tags, "alpine") == ["alpine", "8.12.2-alpine", "8.12.2-alpine3.23", "8.12-alpine", "8.10.5-alpine", "8.6.10-alpine3.23", "8-alpine"]
	assert dcb.tags_like(tags, "8.12.2") == ["latest", "8.12.2", "8"]
	assert dcb.tag_variant("version-1.43.4.10903-e5521bd8c-ls326") == dcb.tag_variant("version-1.44.0.1-0a1b2c3d4-ls1") == ("version", "ls")
	assert dcb.tag_variant("v1.2") == dcb.tag_variant("latest") == () and dcb.tag_variant("3.12-slim-bookworm") == ("slim", "bookworm")
	assert [dcb.image_tag(image) for image in ("redis", "redis:7", "nas:5000/app", "nas:5000/app:x", "redis@sha256:abc", "sha256:abc")] == ["latest", "7", "latest", "x", None, None]


def test_changing_a_tag_marks_the_one_in_use_and_can_show_every_one():
	original = dcb.manager_for, dcb.get_docker_tags, dcb.locate_container_on_host
	owner = MagicMock()
	container = owner.client.containers.get.return_value
	container.attrs = {"Config": {"Image": "redis:8-alpine"}}
	dcb.manager_for, dcb.locate_container_on_host = (lambda ref: owner), (lambda host_id, name: ("abc12", None))
	dcb.get_docker_tags = lambda repo, host_id=None: ["8", "7", "8-alpine", "7-alpine", "latest"]
	ref = f"{HOST}:abc12"
	try:
		with Phone() as phone:
			dcb.set_reply_context(ADMIN)
			dcb.change_tag_container(ref, "cache")
			dcb.save_container_refs(ADMIN, phone.last, [(ref, "cache")])
			dcb.clear_reply_context()
			assert phone.labels()[:3] == ["8-alpine", "7-alpine", text("button_tags_all", 5)], phone.labels()
			assert phone.styles()["8-alpine"] == "success" and not phone.styles()["7-alpine"] and "redis:8-alpine" in phone.reads()
			phone.press(f"tagsAll|{ref}")
			assert phone.labels()[:5] == ["8", "7", "latest", "8-alpine", "7-alpine"] and f"changeTagContainer|{ref}" in phone.data(), phone.labels()
			# One with nothing like it shows them all from the start.
			container.attrs = {"Config": {"Image": "redis:rara"}}
			dcb.set_reply_context(ADMIN)
			dcb.change_tag_container(ref, "cache")
			dcb.clear_reply_context()
			assert len(phone.labels()) == 7 and f"pickFrom|ChangeTag|{ref}" in phone.data(), phone.labels()
	finally:
		dcb.manager_for, dcb.get_docker_tags, dcb.locate_container_on_host = original


# ----------------------------------------------------------------------------
# The channel, and what the bot says of itself
# ----------------------------------------------------------------------------

def test_the_channel_is_told_by_forwarding_a_message_of_it():
	"""Its chatId is nowhere in the app."""
	def forwarded(kind, **content):
		return telebot.types.Message.de_json({
			"message_id": 6, "date": 1, "chat": {"id": ADMIN, "type": "private"}, "from": {"id": ADMIN, "is_bot": False, "first_name": "x"},
			"forward_origin": {"type": kind, "date": 1, **({"chat": {"id": -1001234, "type": "channel", "title": "c"}, "message_id": 9} if kind == "channel" else {"sender_user_name": "x"})}, **content})
	photo = {"photo": [{"file_id": "a", "file_unique_id": "a", "width": 1, "height": 1}]}
	original = dcb.apply_settings_text_value
	told = []
	dcb.apply_settings_text_value = lambda field, raw: told.append((field, raw)) or ("ok", True)
	try:
		assert dcb.forwarded_channel(forwarded("channel", text="hola")) == -1001234
		assert dcb.forwarded_channel(forwarded("hidden_user", text="hola")) is None
		for handler, message in ((dcb.handle_text, forwarded("channel", text="hola")), (dcb.handle_forwarded_media, forwarded("channel", **photo))):
			with Phone() as phone:
				assert not dcb._asked_for_channel(ADMIN, ADMIN)
				dcb.set_reply_context(ADMIN)
				dcb.ask_text_input(ADMIN, "notification_channel", "settings_ask_channel")
				dcb.clear_reply_context()
				assert dcb._asked_for_channel(ADMIN, ADMIN)
				handler(message)
				assert told.pop() == ("notification_channel", "-1001234") and not dcb._asked_for_channel(ADMIN, ADMIN)
	finally:
		dcb.apply_settings_text_value = original


def test_what_the_bot_says_of_itself_stays_and_goes_back():
	"""/version was gone in fifteen seconds, with its links unread."""
	for command in ("/version", "/donate"):
		with Phone() as phone:
			_ordered(command)
			assert phone.data() == ["startCategory|about", "cerrar"], (command, phone.data())


def test_nothing_to_update_says_when_it_was_looked_at():
	original = dcb.pending_updates, dcb.store.last_update_check, dcb.host_registry.status_snapshot
	dcb.pending_updates = lambda: []
	dcb.host_registry.status_snapshot = lambda *a, **kw: {entry["id"]: (True, "") for entry in dcb.host_registry.hosts()}
	try:
		for checked, said in ((datetime.now().isoformat(), "already_updated_all"), (None, "updates_never_checked"), ("ayer", "already_updated_all")):
			dcb.store.last_update_check = lambda: checked
			with Phone() as phone:
				_ordered("/updateall")
				assert phone.reads().startswith(plain(text(said))) and phone.data()[0] == "checkAll", phone.reads()
				assert ("<footer>" in buttons.message_html(phone.message(phone.last))) == (said == "already_updated_all" and checked != "ayer"), phone.reads()
	finally:
		dcb.pending_updates, dcb.store.last_update_check, dcb.host_registry.status_snapshot = original


def test_checking_now_looks_at_every_host_and_answers_on_its_message():
	original = dcb.hosts_with_containers, dcb.registry_update, dcb.pending_updates, dcb.save_container_update_status
	containers = {host: [tb._container(name, "running") for name in names] for host, names in (("h_local", ("a", "b")), ("h_nas", ("c",)))}
	seen, saved = [], []
	dcb.hosts_with_containers = lambda *a, **kw: [({"id": host, "alias": host}, MagicMock(host_id=host), found) for host, found in containers.items()]
	dcb.save_container_update_status = lambda image, name, has_update, host_id=None, versions=None: saved.append((name, has_update, host_id))
	dcb.pending_updates = lambda: []
	def look(client, host_id, container, image, pulled):
		seen.append(container.name)
		if container.name == "b":
			raise RuntimeError("no hay red")
		return container.name == "c", ("1", "2") if container.name == "c" else None
	dcb.registry_update = look
	try:
		with Phone() as phone:
			dcb.set_reply_context(ADMIN)
			menu = dcb.send_message(message="al día", reply_markup=_keyboard([("x", "checkAll")], [("x", "cerrar")])).message_id
			dcb.clear_reply_context()
			phone.press("checkAll")
			deadline = time.time() + 5
			while dcb._checking_all.locked() and time.time() < deadline:
				time.sleep(0.01)
			assert seen == ["a", "b", "c"] and ("c", True, "h_nas") in saved, (seen, saved)
			assert f"toggleUpdate|{dcb.container_ref('h_nas', containers['h_nas'][0])}" in phone.data(menu), phone.data(menu)
			assert "no hay red" in buttons.message_html(phone.message(phone.last)) and len(phone.screen) == 2, phone.screen
			# One at a time.
			with dcb._checking_all:
				dcb.set_reply_context(ADMIN)
				dcb.check_all_updates()
				dcb.clear_reply_context()
			assert phone.reads() == plain(text("checking_already")) and len(seen) == 3
	finally:
		dcb.hosts_with_containers, dcb.registry_update, dcb.pending_updates, dcb.save_container_update_status = original


# ============================================================================
# A MENU AFTER ITS BUTTONS
# ============================================================================

class _Machine(tl.SlowToList):
	"""A Docker that starts, stops and restarts, on which `broken` fall over as soon as they are up and `stuck` cannot be started."""

	def __init__(self, *containers):
		super().__init__([])
		self.broken, self.stuck = set(), set()
		for number, (name, state, service) in enumerate(containers, 1):
			project, _, service = service.partition("/")
			labels = {"com.docker.compose.project": project, "com.docker.compose.service": service or name} if project else {}
			self.entries.append(tl.entry(number, name, state=state, labels=labels))
		self.start = self._start
		self.restart = lambda container_id, **kw: self._start(container_id)

	def _start(self, container_id, **kw):
		data = next(data for data in self.entries if data["Id"] == container_id)
		name = data["Names"][0].lstrip("/")
		if name in self.stuck:
			raise RuntimeError("no space left on device")
		self.stopped.discard(container_id)
		data["State"] = "exited" if name in self.broken else "running"


class _Machines(Phone):
	"""The phone, with the bot on these Dockers, by host."""

	def __init__(self, own=None, **machines):
		super().__init__()
		self.machines, self.own = {f"h_{alias}": machine for alias, machine in machines.items()}, own

	def __enter__(self):
		tb._with_hosts([entry for entry in tb.HOST_FIXTURE if entry["id"] in self.machines], unreachable=())
		clients = {host: tl.FakeClient(machine) for host, machine in self.machines.items()}
		# Through the real one, which is what says that a host is not in use.
		self._client = real = dcb.host_registry.client
		dcb.host_registry.client = lambda host_id: real(host_id) and clients[host_id]
		dcb.forget_managers()
		self._undo = tb._pretend_to_be(MagicMock(id=self.own)) if self.own else lambda: None
		return super().__enter__()

	def __exit__(self, *exc):
		super().__exit__(*exc)
		self._undo()
		dcb.host_registry.client = self._client
		dcb.forget_managers()
		tl.container_listing._stopped_at.clear()
		tb._restore_hosts()

	@property
	def menu(self):
		return min(self.screen) if self.screen else None

	def shows(self):
		"""The menu's buttons, without the ones to go back and out."""
		return [label for label in self.labels(self.menu) if label not in (text("button_back"), text("button_close"))]

	def tap(self, label):
		found = [b.callback_data for row in self.keyboard(self.menu).keyboard for b in row if label in b.text]
		assert found, (label, self.labels(self.menu))
		self.press(found[0], self.menu)
		return self.shows() if self.screen else None


@contextlib.contextmanager
def _projects_apart():
	"""As with more containers than fit in a list, where each project has a screen of its own."""
	most, dcb.FOLDED_MAX = dcb.FOLDED_MAX, 0
	try:
		yield
	finally:
		dcb.FOLDED_MAX = most


def test_what_is_stopped_leaves_the_menu():
	"""On Docker 23 to 27 it stayed, with a check, as in /restart; and a project with everything stopped never went back to the list."""
	with _projects_apart(), _Machines(local=_Machine(("web", "running", ""), ("dns", "running", ""), ("app", "running", "media"), ("db", "running", "media"))) as phone:
		_ordered("/stop")
		assert phone.shows() == ["📦 media (2)", "🟢 dns", "🟢 web"], phone.shows()
		assert phone.tap("web") == ["📦 media (2)", "🟢 dns"]
		stop_project = f"⏹️ {text('button_stop_project')}"
		assert phone.tap("media") == ["🟢 app", "🟢 db", stop_project]
		assert phone.tap("app") == ["🟢 db", stop_project]
		assert phone.tap("db") == ["🟢 dns"]


def _folds(phone, message_id=None):
	"""Each part of the menu that unfolds: what it says, whether it is unfolded, and its buttons."""
	blocks = phone.screen[message_id or phone.menu]["blocks"]
	return [(plain(buttons._text_html(block["summary"])), bool(block.get("is_open")),
				[button["text"] for row in block["blocks"] if row["type"] == "buttons" for button in row["buttons"]])
			for block in blocks if block["type"] == "details"]


def test_projects_are_folded_in_the_list_and_the_one_acted_on_stays_open():
	"""Each was a screen of its own: into it, stop something, out again, for every project."""
	whole = f"⏹️ {text('button_stop_project')}"
	fleet = (("web", "running", ""), ("app", "running", "media"), ("db", "running", "media"), ("one", "running", "otro"), ("two", "exited", "otro"))
	with _Machines(local=_Machine(*fleet)) as phone:
		_ordered("/stop")
		assert _folds(phone) == [("📦 media (2)", False, ["🟢 app", "🟢 db", whole]), ("📦 otro (1)", False, ["🟢 one", whole])]
		assert text("list_alone") in phone.reads(phone.menu) and phone.shows()[-1] == "🟢 web"
		phone.tap("app")
		assert _folds(phone) == [("📦 media (1)", True, ["🟢 db", whole]), ("📦 otro (1)", False, ["🟢 one", whole])], _folds(phone)
		phone.press(next(b.callback_data for row in phone.keyboard(phone.menu).keyboard for b in row if b.text == whole), phone.menu)
		assert _folds(phone) == [("📦 otro (1)", False, ["🟢 one", whole])], _folds(phone)
		phone.tap("one")
		# With no project left there is nothing to tell the rest apart from.
		assert phone.shows() == ["🟢 web"] and text("list_alone") not in phone.reads(phone.menu)
		phone.tap("web")
		assert phone.reads(phone.menu).startswith(plain(text("start_title"))), "sin nada que parar, vuelve a /start"


def test_a_check_in_a_project_folded_in_the_list():
	machine = _Machine(("bot", "running", "casa"), ("app", "running", "casa"), ("db", "exited", "casa"))
	machine.stuck.add("db")
	with _Machines(own=machine.entries[0]["Id"], local=machine) as phone:
		_ordered("/restart")
		assert _folds(phone)[0][:2] == ("📦 casa (2)", False), "el bot no se cuenta"
		phone.tap(text("button_restart_project"))
		assert _folds(phone) == [("📦 casa (2)", True, ["✅ app", "🔴 db", f"🔄 {text('button_restart_project')}"])], _folds(phone)


def test_back_to_a_list_finds_the_project_open():
	"""A question asked from a container of it: folded again, going back meant looking for it."""
	with _Machines(local=_Machine(("app", "running", "media"), ("db", "running", "media"), ("a1", "running", "otro"), ("a2", "running", "otro"))) as phone:
		_ordered("/delete")
		phone.tap("app")
		assert phone.data()[-2:] == [dcb.PREVIOUS_SCREEN, "cerrar"], phone.data()
		phone.press(dcb.PREVIOUS_SCREEN)
		assert [fold[:2] for fold in _folds(phone)] == [("📦 media (2)", True), ("📦 otro (2)", False)], _folds(phone)


def test_a_list_too_long_to_fold_has_a_screen_for_each_project():
	many = [(f"c{n:03d}", "running", "") for n in range(dcb.FOLDED_MAX - 3)]
	project = [("app", "running", "media"), ("db", "running", "media")]
	with _Machines(local=_Machine(*many, *project)) as phone:
		_ordered("/logs")
		assert [fold[0] for fold in _folds(phone)] == ["📦 media (2)"]
		assert len(harness.keyboard_callbacks(phone.keyboard())) <= 100
	with _Machines(local=_Machine(*many, ("x", "running", ""), *project)) as phone:
		_ordered("/logs")
		assert not _folds(phone) and phone.shows()[0] == "📦 media (2)", phone.shows()[:2]


def test_where_nothing_folds_each_button_says_its_project():
	with _Machines(local=_Machine(("app", "running", "media"), ("db", "running", "media"), ("web", "running", ""))) as phone:
		phone.refuses_rich = True
		_ordered("/stop")
		shown = phone.screen[phone.menu]
		assert harness.keyboard_labels(shown["markup"])[:4] == ["media · 🟢 app", "media · 🟢 db", f"media · ⏹️ {text('button_stop_project')}", "🟢 web"]
		assert "📦" not in shown["text"], shown["text"]


def test_back_from_a_command_unfolds_its_category_in_start():
	with _Machines(local=_Machine(("web", "running", ""), ("app", "exited", ""))) as phone:
		dcb.set_reply_context(ADMIN)
		dcb.send_start_menu()
		dcb.clear_reply_context()
		assert [fold[0] for fold in _folds(phone) if fold[1]] == [text("start_cat_containers")]
		phone.press("startCommand|logs")
		phone.press("startCategory|diagnose")
		assert [fold[0] for fold in _folds(phone) if fold[1]] == [text("start_cat_diagnose")], _folds(phone)
		# A menu of before, whose categories were screens, opens this one.
		phone.press("startCommand|prune")
		phone.press("startCategory|system")
		assert [fold[0] for fold in _folds(phone) if fold[1]] == [text("start_cat_system")]


def test_a_check_is_only_for_what_was_restarted_and_is_up():
	"""One that fell over as soon as it was started was back in /run with a check, as if it had worked."""
	machine = _Machine(("web", "running", ""), ("falla", "exited", ""), ("dns", "running", ""))
	machine.broken.add("falla")
	with _Machines(local=machine) as phone:
		_ordered("/run")
		assert phone.tap("falla") == ["🔴 falla"]
		phone.screen.clear()
		_ordered("/restart")
		assert phone.tap("web") == ["🟢 dns", "✅ web", "🔴 falla"]
		assert phone.tap("falla") == ["🟢 dns", "✅ web", "🔴 falla"]
		phone.screen.clear()
		_ordered("/stop")
		# Stopped, and up again on its own by the time the menu is painted.
		machine.stop = lambda container_id, **kw: None
		assert phone.tap("web") == ["🟢 dns", "🟢 web"]


def test_restarting_a_project_checks_what_came_back():
	"""Every container got its check, the one that could not be started and the bot, which is left alone, among them."""
	machine = _Machine(("bot", "running", "casa"), ("app", "running", "casa"), ("db", "running", "casa"))
	machine.stuck.add("db")
	with _projects_apart(), _Machines(own=machine.entries[0]["Id"], local=machine) as phone:
		_ordered("/restart")
		assert phone.shows() == ["📦 casa (2)"]
		restart_project = f"🔄 {text('button_restart_project')}"
		assert phone.tap("casa") == ["🟢 app", "🟢 db", restart_project], phone.shows()
		assert phone.tap(restart_project) == ["✅ app", "🔴 db", restart_project], phone.shows()


def test_a_project_with_only_the_bot_left_is_not_offered():
	"""It was, as "(0)", and inside there was the bot, which cannot be stopped from here."""
	machine = _Machine(("bot", "running", "casa"), ("app", "running", "casa"), ("db", "exited", "casa"), ("web", "running", ""))
	with _projects_apart(), _Machines(own=machine.entries[0]["Id"], local=machine) as phone:
		_ordered("/stop")
		assert phone.tap("casa")[:-1] == ["🟢 app"]
		assert phone.tap("app") == ["🟢 web"]
		phone.screen.clear()
		_ordered("/stop")
		assert phone.shows() == ["🟢 web"]


def test_exec_still_offers_the_bot_after_a_project():
	"""The list as it is painted again had rules of its own, and the bot was gone from it."""
	machine = _Machine(("bot", "running", ""), ("app", "running", "casa"), ("db", "running", "casa"))
	with _projects_apart(), _Machines(own=machine.entries[0]["Id"], local=machine) as phone:
		_ordered("/exec")
		offered = phone.shows()
		assert offered == ["📦 casa (2)", "👑 bot"], offered
		assert phone.tap("casa") == ["🟢 app", "🟢 db"]
		assert phone.tap(text("button_back")) == offered


def test_every_replica_of_a_service_is_in_its_project():
	"""Kept by service, of three only one was there, and the rest could not be reached."""
	workers = [(f"m-worker-{n}", "running", "m/worker") for n in (1, 2, 3)]
	with _projects_apart(), _Machines(local=_Machine(*workers, ("m-web-1", "running", "m/web"))) as phone:
		_ordered("/stop")
		assert phone.shows() == ["📦 m (4)"]
		assert phone.tap("m (4)")[:-1] == ["🟢 m-web-1", "🟢 m-worker-1", "🟢 m-worker-2", "🟢 m-worker-3"]
		assert phone.tap("m-worker-2")[:-1] == ["🟢 m-web-1", "🟢 m-worker-1", "🟢 m-worker-3"]
		phone.screen.clear()
		_ordered("/compose")
		assert phone.tap("m (4)") == ["🟢 m-web-1", "🟢 m-worker-1", "🟢 m-worker-3", "🔴 m-worker-2"]
		info = dcb.manager(HOST).get_project_info_formatted("m")
		assert all(f">{name}</tg-button>" in info for name in ("web", "m-worker-1", "m-worker-2", "m-worker-3")), info


def test_a_paused_container_reads_as_paused_inside_its_project():
	"""It was red there, as if stopped, and orange in the list outside."""
	with _projects_apart(), _Machines(local=_Machine(("app", "paused", "m"), ("db", "running", "m"), ("web", "paused", ""))) as phone:
		_ordered("/restart")
		assert phone.shows() == ["📦 m (2)", "🟠 web"]
		assert phone.tap("m (2)")[:-1] == ["🟢 db", "🟠 app"]


def test_another_host_opens_on_its_first_page():
	"""It opened there, and jumped to the page the other host's list was on as soon as something was done in it."""
	many = lambda: _Machine(*((f"c{n:03d}", "running", "") for n in range(100)))
	with _Machines(local=many(), nas=many()) as phone:
		_ordered("/restart")
		phone.press(f"pickHost|Restart|{HOST}")
		assert "c080" in phone.tap("▶️")[0]
		phone.press("pickHosts|Restart")
		phone.press("pickHost|Restart|h_nas")
		assert phone.shows()[0] == "🟢 c000"
		assert phone.tap("c000")[0] == "✅ c000"


def test_what_ends_late_is_not_checked_in_another_menu():
	"""The message can be another host's list by the time a slow container is back."""
	with _Machines(local=_Machine(("web", "running", ""), ("dns", "running", "")), nas=_Machine(("web", "running", ""), ("plex", "running", ""))) as phone:
		_ordered("/restart")
		phone.press(f"pickHost|Restart|{HOST}")
		menu = phone.menu

		def meanwhile(container_id, **kw):
			dcb.render_picker_for_host(ADMIN, menu, "Restart", "h_nas")
		phone.machines[HOST].restart = meanwhile
		assert phone.tap("web") == ["🟢 plex", "🟢 web"]
		assert phone.tap("web") == ["🟢 plex", "✅ web"]


# ============================================================================
# QUESTIONS LEFT OPEN, MUTES AND DOUBLE TAPS
# ============================================================================

def _asked(ask, user=ADMIN):
	dcb.set_reply_context(ADMIN)
	ask(user)
	dcb.clear_reply_context()


def test_a_typed_answer_is_for_the_last_question():
	"""An /exec left asking took for its command the name typed for a host."""
	with _Machines(local=_Machine(("web", "running", "")), nas=_Machine(("web", "running", ""))) as phone:
		_ordered("/exec")
		phone.press(f"pickHost|Exec|{HOST}")
		phone.tap("web")
		_asked(lambda user: dcb.ask_text_input(user, "host_rename:h_nas", "settings_host_ask_name", back_to="hosts", prompt_args=("nas",)))
		phone.type("servidor")
		assert dcb.host_alias("h_nas") == "servidor"
		# And with that one answered, the one before is still there to answer.
		phone.type("ls")
		assert "ls" in phone.reads() and any(data.startswith("exec|") for data in phone.data()), phone.reads()
		# The same with /schedule, which keeps its questions apart.
		_asked(lambda user: dcb.ask_mute(user))
		_ordered("/schedule")
		phone.press("schedAdd")
		phone.type("copia")
		state = schedules.load_state(ADMIN)
		assert state and state["asking"] != "name" and not dcb.is_muted(), state


def test_taking_away_anothers_question_ends_it():
	"""In a group, one admin's Back left the other's question waiting: the next thing they wrote was the answer."""
	other, original = ADMIN + 1, (dcb.is_admin, dcb.ADMIN_IDS)
	dcb.is_admin, dcb.ADMIN_IDS = (lambda user: True), frozenset((str(ADMIN), str(ADMIN + 1)))
	try:
		for button in ("cancelTextInput", "cerrar"):
			with Phone() as phone:
				_asked(lambda user: dcb.ask_text_input(user, "host_rename:h_local", "settings_host_ask_name", back_to="hosts", prompt_args=("casa",)), other)
				assert dcb.load_text_input_state(other)
				phone.press(button)
				assert not dcb.load_text_input_state(other), button
	finally:
		dcb.is_admin, dcb.ADMIN_IDS = original


def test_back_on_an_old_question_leaves_the_new_one_open():
	with Phone() as phone:
		_asked(lambda user: dcb.ask_text_input(user, "notification_channel", "settings_ask_channel"))
		old = phone.last
		_asked(lambda user: dcb.ask_text_input(user, "host_rename:h_local", "settings_host_ask_name", back_to="hosts", prompt_args=("casa",)))
		phone.press("cancelTextInput", old)
		assert dcb.load_text_input_state(ADMIN)["field"] == "host_rename:h_local"


def test_back_from_a_question_goes_to_the_screen_it_was_asked_on():
	"""Renaming a host went back to the list of hosts, and the interval past its own choices."""
	with _Machines(local=_Machine(), nas=_Machine()) as phone:
		for send, asks, there in ((lambda: dcb.send_settings_menu(screen="host:h_nas"), "settingsHostRename|h_nas", "settingsHostPause|h_nas"),
								(lambda: dcb.send_settings_menu(screen="host:h_nas"), "settingsHostUrl|h_nas", "settingsHostPause|h_nas"),
								(lambda: dcb.send_settings_menu(screen="updates"), "settingsAskInterval", "settingsAskInterval")):
			_asked(lambda user: send())
			phone.press(asks)
			phone.press("cancelTextInput")
			assert there in phone.data(), (asks, phone.data())


def test_testing_a_host_again_says_how_it_went():
	"""The screen says the same as before nearly always, and the tap seemed to do nothing."""
	original = dcb.host_registry.host_status
	try:
		for status, said in (((True, None), "settings_host_ok"), ((False, "refused"), "settings_host_failed")):
			with _Machines(local=_Machine(), nas=_Machine()) as phone:
				dcb.host_registry.host_status = lambda host_id: status
				_asked(lambda user: dcb.send_settings_menu(screen="host:h_nas"))
				answers = []
				dcb.bot.answer_callback_query = lambda *a, **kw: answers.append(kw.get("text"))
				phone.press("settingsHostTest|h_nas")
				assert answers == [text(said)] and text(said) in phone.reads() and len(phone.screen) == 1, (answers, phone.reads())
	finally:
		dcb.host_registry.host_status = original


@contextlib.contextmanager
def _slow_restart(machine):
	"""Around what is done while a container restarts: gives what lets it end, and how many were asked for."""
	asked, go = [], threading.Event()
	def restart(container_id, **kw):
		asked.append(container_id)
		go.wait(10)
		machine._start(container_id)
	machine.restart = restart
	try:
		yield go, asked
	finally:
		go.set()


def _pressed_meanwhile(phone, data, message_id, asked):
	"""Presses something that is slow, on a thread of its own, once Docker has been asked for it."""
	pressing = threading.Thread(target=dcb.button_controller, args=(phone.call(data, message_id),))
	pressing.start()
	deadline = time.time() + 5
	while not asked and time.time() < deadline:
		time.sleep(0.005)
	assert asked, data
	return pressing


def test_a_task_that_ends_does_not_cover_what_was_opened_meanwhile():
	"""
	Its menu stays while it runs, and it was painted over the question opened
	on it: the next loose message was taken for the answer to a question that
	was not there. Closed, the menu came back.
	"""
	machine = _Machine(("web", "running", ""))
	# So many that their menu takes several messages.
	tasks = [dcb.schedule_manager.add({"name": f"tarea {n}", "cron": "@daily", "action": "restart", "container": "web", "host": HOST}) for n in range(30)]
	number = tasks[0]["id"]
	try:
		with _Machines(local=machine) as phone, _slow_restart(machine) as (go, asked):
			_asked(lambda user: schedules.send_task(tasks[0]))
			details = phone.last
			running = _pressed_meanwhile(phone, f"schedRun|{number}", details, asked)
			phone.press(f"schedField|{number}|name", details)
			question = phone.reads(details)
			go.set()
			running.join()
			assert phone.reads(details) == question and "schedCancel" in phone.data(details), phone.reads(details)
		with _Machines(local=machine) as phone, _slow_restart(machine) as (go, asked):
			_ordered("/schedule")
			pieces = sorted(phone.screen)
			running = _pressed_meanwhile(phone, f"schedMenuRun|{number}", pieces[0], asked)
			phone.press("cerrar", pieces[-1])
			go.set()
			running.join()
			assert len(pieces) > 1 and [plain(text("restarted_container", "web")) in said for said, _rang in phone.sounds()] == [True], phone.sounds()
	finally:
		for task in tasks:
			dcb.schedule_manager.delete(task["id"])
			schedules.forget_run(task["id"])


def test_a_task_being_run_is_not_run_again():
	"""Its button stays while it runs: two administrators, or one that waits a while, had it done twice."""
	machine = _Machine(("web", "running", ""))
	task = dcb.schedule_manager.add({"name": "copia", "cron": "@daily", "action": "restart", "container": "web", "host": HOST})
	try:
		with _Machines(local=machine) as phone, _slow_restart(machine) as (go, asked):
			_ordered("/schedule")
			menu, run = phone.last, f"schedMenuRun|{task['id']}"
			running = _pressed_meanwhile(phone, run, menu, asked)
			answers = []
			dcb.bot.answer_callback_query = lambda *a, **kw: answers.append(kw.get("text"))
			dcb._left_messages.clear()
			dcb.button_controller(phone.call(run, menu))
			assert len(asked) == 1 and answers == [text("schedule_running_already")], (asked, answers)
			go.set()
			running.join()
			# And once it has ended it can be, though not in the same second.
			dcb._left_messages.clear()
			dcb._painted_at.clear()
			dcb.button_controller(phone.call(run, menu))
			assert len(asked) == 2, asked
	finally:
		dcb.schedule_manager.delete(task["id"])
		schedules.forget_run(task["id"])


def test_a_schedule_menu_from_before_an_update_knows_the_way_back():
	"""Sent before its containers could be opened, it kept nothing of what it shows: painted again they can, and Back went to /info."""
	task = dcb.schedule_manager.add({"name": "copia", "cron": "@daily", "action": "restart", "container": "web", "host": HOST})
	try:
		with _Machines(local=_Machine(("web", "running", ""))) as phone:
			_ordered("/schedule")
			menu = phone.last
			dcb.clear_trail(ADMIN, menu)
			phone.press(f"schedMenuSwitch|{task['id']}|off", menu)
			phone.press(f"schedContainer|{task['id']}", menu)
			phone.press("infoBack", menu)
			assert phone.reads(menu).startswith(plain(text("schedule_menu_title"))), phone.reads(menu)
	finally:
		dcb.schedule_manager.delete(task["id"])


def test_what_a_slow_host_answers_does_not_cover_what_was_opened_meanwhile():
	"""The hosts, from /start, and the container of a task were painted over the question opened while they were asked for."""
	task = dcb.schedule_manager.add({"name": "copia", "cron": "@daily", "action": "restart", "container": "web", "host": HOST})
	number = task["id"]
	try:
		for slow, opened, pressed, meanwhile in (
				("hosts_with_containers", "/start", "startHosts", ("startCommand|schedule", "schedAdd")),
				("locate_container_on_host", "/schedule", f"schedContainer|{number}", (f"schedOpen|{number}", f"schedField|{number}|name"))):
			original, asked, go = getattr(dcb, slow), [], threading.Event()
			def answers_late(*args, **kwargs):
				if not asked:
					asked.append(slow)
					go.wait(10)
				return original(*args, **kwargs)
			with _Machines(local=_Machine(("web", "running", "")), nas=_Machine(("plex", "running", ""))) as phone:
				_ordered(opened)
				menu = phone.last
				setattr(dcb, slow, answers_late)
				try:
					answering = _pressed_meanwhile(phone, pressed, menu, asked)
					for data in meanwhile:
						phone.press(data, menu)
					question = phone.reads(menu), phone.data(menu)
				finally:
					go.set()
					setattr(dcb, slow, original)
				answering.join()
				assert (phone.reads(menu), phone.data(menu)) == question and "schedCancel" in question[1], (pressed, phone.reads(menu))
	finally:
		dcb.schedule_manager.delete(number)


def test_a_menu_closed_too_late_to_be_deleted_does_not_come_back():
	"""Past 48 hours Telegram leaves its text there, without buttons: the task that ended painted it again with all of them."""
	machine = _Machine(("web", "running", ""))
	task = dcb.schedule_manager.add({"name": "copia", "cron": "@daily", "action": "restart", "container": "web", "host": HOST})
	try:
		with _Machines(local=machine) as phone, _slow_restart(machine) as (go, asked):
			_ordered("/schedule")
			menu = phone.last
			phone.old.add(menu)
			running = _pressed_meanwhile(phone, f"schedMenuRun|{task['id']}", menu, asked)
			phone.press("cerrar", menu)
			go.set()
			running.join()
			assert menu in phone.screen and phone.data(menu) == [], phone.data(menu)
	finally:
		dcb.schedule_manager.delete(task["id"])
		schedules.forget_run(task["id"])


def test_a_host_is_tested_once_and_not_over_what_was_opened_meanwhile():
	"""Down, it was asked twice, five seconds each, and the second painted it over the list gone back to."""
	original, asked, go = dcb.host_registry.host_status, [], threading.Event()
	try:
		with _Machines(local=_Machine(), nas=_Machine()) as phone:
			_asked(lambda user: dcb.send_settings_menu(screen="host:h_nas"))
			menu = phone.last
			def silent(host_id):
				asked.append(host_id)
				go.wait(10)
				return False, "refused"
			dcb.host_registry.host_status = silent
			testing = _pressed_meanwhile(phone, "settingsHostTest|h_nas", menu, asked)
			dcb.host_registry.host_status = original
			phone.press("settingsHosts", menu)
			hosts = phone.reads(menu)
			go.set()
			testing.join()
			assert asked == ["h_nas"] and phone.reads(menu) == hosts, (asked, phone.reads(menu))
	finally:
		dcb.host_registry.host_status = original
		go.set()


def test_the_page_of_a_long_restart_list_is_the_one_being_looked_at():
	"""Gone back to the first page while one of the second restarted, the list jumped to the second when it ended."""
	machine = _Machine(*[(f"c{number:03d}", "running", "") for number in range(95)])
	multiple = store.get("bot.multi_selection")
	store.set("bot.multi_selection", True)
	try:
		with _Machines(local=machine) as phone, _slow_restart(machine) as (go, asked):
			_ordered("/restart")
			menu = phone.last
			page = lambda: next(label for label in phone.labels(menu) if re.fullmatch(r"\d/\d", label))
			phone.press(f"pickPage|Restart|{HOST}|1", menu)
			restarting = _pressed_meanwhile(phone, [data for data in phone.data(menu) if data.startswith("restart|")][-1], menu, asked)
			phone.press(f"pickPage|Restart|{HOST}|0", menu)
			go.set()
			restarting.join()
			assert page() == "1/2", page()
	finally:
		store.set("bot.multi_selection", multiple)


def test_a_bot_known_only_by_its_name_still_updates_itself():
	"""Not knowing its id was taken for not knowing which one it is, and what it was set to do on its own was only announced."""
	image = "dgongut/docker-controller-bot:latest"
	machine = _Machine(("yo", "running", ""), ("otro", "running", ""), ("web", "running", ""))
	for data in machine.entries:
		data["Labels"] = {"DCB-Auto-Update": "true"}
		if data["Names"] != ["/web"]:
			data["Image"] = data["_image"] = image
	original = dcb.registry_update, dcb.own_container, dcb.CONTAINER_NAME
	dcb.registry_update = lambda *a, **kw: (True, ("1.0", "1.1"))
	dcb.own_container = lambda *a: None
	try:
		for name, updated in (("yo", ["yo", "web"]), (None, ["web"])):
			dcb.CONTAINER_NAME = name
			with _Machines(local=machine):
				monitor, owner = dcb.DockerUpdateMonitor(), dcb.manager(HOST)
				monitor._auto_targets, monitor._decided = [], 0
				monitor._check_host(dcb.host_registry.host(HOST), owner, False, owner.list_containers())
				assert [target[2] for target in monitor._auto_targets] == updated, (name, monitor._auto_targets)
	finally:
		dcb.registry_update, dcb.own_container, dcb.CONTAINER_NAME = original


def test_what_the_bot_may_be_behind_is_not_updated():
	"""Not knowing which one it is, it did not see it was behind the VPN being updated, which stops what is behind."""
	vpn, other = "a" * 64, "b" * 64
	behind = MagicMock(attrs={"HostConfig": {"NetworkMode": f"container:{vpn}"}, "Config": {"Image": "dgongut/docker-controller-bot:latest"}})
	web = MagicMock(attrs={"HostConfig": {"NetworkMode": f"container:{other}"}, "Config": {"Image": "nginx"}})
	owner = MagicMock(host_id=dcb.host_registry.local_host_id())
	# One that is gone by the time it is looked at does not hide the others.
	def listed(ignore_removed=False):
		if not ignore_removed:
			raise Exception("No such container")
		return [web, behind]
	owner.client.containers.list = listed
	original = dcb.own_container, dcb.CONTAINER_NAME
	dcb.own_container, dcb.CONTAINER_NAME = lambda *a: None, None
	try:
		assert dcb.bot_shares_namespace_with(owner, MagicMock(id=vpn))
		assert not dcb.bot_shares_namespace_with(owner, MagicMock(id=other)), "ese es otro"
	finally:
		dcb.own_container, dcb.CONTAINER_NAME = original


def _message(typed, user, chat, kind):
	message = MagicMock(text=typed, message_id=5, id=5, message_thread_id=None, reply_to_message=None, forward_origin=None)
	message.from_user.id, message.from_user.username = user, "test"
	message.chat.id, message.chat.type, message.chat.is_forum = chat, kind, False
	return message


def test_only_administrators_are_attended_and_only_where_they_may():
	"""A command, a button and a typed answer, from who is not one and from a group the bot was added to: nothing is done nor shown."""
	stranger, group = 666, -100999
	machine = _Machine(("web", "running", ""))
	asked = []
	machine.restart = lambda container_id, **kw: asked.append(container_id)
	with _Machines(local=machine) as phone:
		_ordered("/restart")
		menu = phone.last
		before = {message_id: phone.reads(message_id) for message_id in phone.screen}
		told, answers = [], []
		dcb._not_admin_told.clear()
		send = dcb.bot.send_message
		dcb.bot.send_message = lambda chat_id, message, **kw: told.append((chat_id, message)) or MagicMock()
		dcb.bot.answer_callback_query = lambda *a, **kw: answers.append(kw.get("text"))
		try:
			for user, chat, kind in ((stranger, stranger, "private"), (stranger, group, "supergroup"), (ADMIN, group, "supergroup"), (ADMIN, stranger, "private")):
				press = phone.call(next(data for data in phone.data(menu) if data.startswith("restart|")), menu)
				press.from_user.id, press.message.chat = user, MagicMock(id=chat, type=kind, is_forum=False)
				dcb.button_controller(press)
				for typed in ("/restart web", "/list", "/start"):
					dcb.command_controller(_message(typed, user, chat, kind))
				dcb.handle_text(_message("hola", user, chat, kind))
		finally:
			dcb.bot.send_message = send
		assert asked == [] and {message_id: phone.reads(message_id) for message_id in phone.screen} == before, (asked, phone.sounds())
		# Told once an hour, in private, and nothing else to anybody.
		assert told == [(stranger, text("user_not_admin"))], told
		assert set(answers) == {"❌"}, answers


def test_an_anonymous_answer_to_a_question_is_not_the_administrators():
	"""A question is answered by whoever it was asked, where it was asked."""
	with _Machines(local=_Machine()) as phone:
		_asked(lambda user: dcb.ask_text_input(user, "host_rename:h_local", "settings_host_ask_name", back_to="hosts", prompt_args=("casa",)))
		question = phone.last
		dcb.handle_text(_message("intruso", 666, 666, "private"))
		dcb.handle_text(_message("intruso", ADMIN, -100999, "supergroup"))
		assert dcb.host_registry.alias("h_local") == "casa" and list(phone.screen) == [question], phone.sounds()
		phone.type("sotano")
		assert dcb.host_registry.alias("h_local") == "sotano"


def test_a_name_two_hosts_have_is_asked_about_and_goes_to_the_one_chosen():
	"""Typed after a command. Acting on the first one found would be the other machine's half of the time."""
	local, nas = _Machine(("web", "running", ""), ("solo", "running", "")), _Machine(("web", "running", ""))
	asked = []
	local.restart = lambda container_id, **kw: asked.append("local")
	nas.restart = lambda container_id, **kw: asked.append("nas")
	with _Machines(local=local, nas=nas) as phone:
		_ordered("/restart web")
		assert plain(text("container_on_several_hosts", "web")) in phone.reads() and asked == [], phone.reads()
		phone.press(next(data for data in phone.data() if data.startswith("restart|h_nas")))
		assert asked == ["nas"], asked
		# Named with its host, or being the only one, there is nothing to ask.
		for typed, where in (("/restart casa:web", "local"), ("/restart nas:web", "nas"), ("/restart solo", "local")):
			asked.clear()
			_ordered(typed)
			assert asked == [where], (typed, asked, phone.reads())
		asked.clear()
		_ordered("/restart nadie")
		assert asked == [] and "nadie" in phone.reads(), phone.reads()


def test_the_bot_updates_itself_through_the_updater_on_its_own_docker():
	"""It cannot recreate itself: another container does, on the socket of its own machine, whichever screen it was pressed on."""
	machine = _Machine(("yo", "running", ""), ("web", "running", ""))
	own = machine.entries[0]["Id"]
	with _Machines(own=own, local=machine, nas=_Machine(("yo", "running", ""))) as phone:
		launched = []
		local = dcb.host_registry.client(HOST)
		local.containers.run = lambda image, **kw: launched.append((image, kw)) or MagicMock()
		waited, dcb.wait_for_updater = dcb.wait_for_updater, lambda container: None
		running, dcb.self_update_running = dcb.self_update_running, lambda client: client is not local
		try:
			owner = dcb.manager(HOST)
			for tag, environment in ((None, {"CONTAINER_NAME": "yo"}), ("5.9.0", {"CONTAINER_NAME": "yo", "TAG": "5.9.0"})):
				launched.clear()
				assert owner.update(own[:dcb.CONTAINER_ID_LENGTH], "yo", None, dcb.bot, tag=tag) == text("self_update_message")
				[(image, options)] = launched
				assert image == dcb.UPDATER_IMAGE and options["name"] == dcb.UPDATER_CONTAINER_NAME and options["environment"] == environment, options
				assert options["volumes"] == {"/var/run/docker.sock": {"bind": "/var/run/docker.sock", "mode": "rw"}}, options
				assert store.state_get("self_update_from") == dcb.VERSION
			# One at a time.
			dcb.self_update_running = lambda client: True
			launched.clear()
			assert owner.update(own[:dcb.CONTAINER_ID_LENGTH], "yo", None, dcb.bot) == text("error_update_running", "yo") and not launched
			# One called the same on another machine is not it.
			assert not dcb.is_own_container("h_nas", "x" * 5, "yo")
		finally:
			dcb.wait_for_updater, dcb.self_update_running = waited, running
			store.state_set("self_update_from", None)


def test_a_button_whose_names_are_forgotten_says_it_is_no_longer_good():
	"""After a week it named the hash of the project, or five characters of an id, and said that they did not exist, with them running."""
	with _Machines(local=_Machine(("m-web", "running", "m/web"), ("m-db", "running", "m/db"))) as phone:
		_ordered("/stop")
		menu, whole = phone.last, next(data for data in phone.data() if data.startswith("stopWholeProject|"))
		dcb.delete_cache_item(dcb.PROJECT_HASH_CACHE_KEY)
		phone.press(whole, menu)
		assert phone.reads() == plain(text("error_invalid_selection")) and "m-web" in str(phone.machines["h_local"].entries), phone.reads()


def test_a_name_in_an_old_notice_still_opens_its_container():
	"""Of a message too old Telegram says neither when it was sent nor what it says, and the container was said not to exist."""
	machine = _Machine(("web", "running", ""))
	with _Machines(local=machine) as phone:
		monitor = dcb.DockerEventMonitor(HOST)
		monitor._handle_event({"Type": "container", "Action": "start", "Actor": {"ID": machine.entries[0]["Id"], "Attributes": {"name": "web"}}})
		notice = phone.last
		call = phone.call(phone.data(notice)[0], notice)
		call.message = telebot.types.InaccessibleMessage(chat=MagicMock(id=ADMIN, type="private", is_forum=False), message_id=notice, date=0)
		dcb.button_controller(call)
		assert phone.reads().startswith("🟢 web") and "infoBack" in phone.data(), phone.sounds()
		# And under it: it is not known to be a menu, to take its place.
		assert phone.last != notice and notice in phone.screen


def test_the_name_of_a_service_does_not_open_another_container():
	"""With the names of a list forgotten and its container recreated, «db» of a project opened the one called db."""
	machine = _Machine(("m-web", "running", "m/web"), ("m-db", "running", "m/db"), ("db", "running", ""))
	with _Machines(local=machine) as phone:
		_ordered("/list")
		listed, ref = phone.last, _refs(phone, "m-db")
		dcb.clear_container_cache(ADMIN, listed)
		recreated = next(data for data in machine.entries if data["Names"] == ["/m-db"])
		recreated["Id"] = "f0f0f0" + recreated["Id"][6:]
		phone.press(ref, listed)
		assert phone.reads() == plain(text("error_invalid_selection")), phone.reads()
		# Nor from a piece of a long one, which has no button to close it.
		assert buttons.link_text(f'{buttons.link("db", ref)} {buttons.link("web", "open|x")}', ref) is None


def test_back_in_a_long_list_is_to_where_it_was_picked():
	"""From a container on the second page it went to the first, and from one of a project with a screen of its own, to the list of them."""
	many = [(f"c{number:03d}", "running", "") for number in range(95)]
	with _Machines(local=_Machine(*many, ("m-web", "running", "m/web"), ("m-db", "running", "m/db"))) as phone:
		for typed, opens in (("/info", "info"), ("/logs", "logs")):
			_ordered(typed)
			menu, project = phone.last, next(data for data in phone.data() if data.startswith("enter"))
			for leads_there in (f"pickPage|{typed[1:].capitalize()}|{HOST}|1", project):
				phone.press(leads_there, menu)
				was = phone.reads(menu), phone.data(menu)
				phone.press([data for data in was[1] if data.startswith(f"{opens}|")][-1], menu)
				phone.press(next(data for data in phone.data(menu) if data.startswith(("infoBack", "pickFrom"))), menu)
				assert (phone.reads(menu), phone.data(menu)) == was, (typed, leads_there, phone.data(menu)[-4:])
				assert phone.log == [("edit", menu)], "sin pasar por la lista de todos"
				phone.press(next(data for data in phone.data(menu) if data.startswith(("pickPage", "backTo"))), menu)
			phone.press("cerrar", menu)


def test_a_double_tap_on_a_switch_counts_once():
	"""The second put it back as it was. Worst on resuming a host that does not answer, whose screen takes seconds."""
	with _Machines(local=_Machine(), nas=_Machine()) as phone:
		_asked(lambda user: dcb.send_settings_menu(screen="host:h_nas"))
		call = phone.call("settingsHostPause|h_nas", phone.last)
		dcb.button_controller(call)
		dcb.button_controller(call)
		assert dcb.host_registry.is_paused("h_nas")
		_asked(lambda user: dcb.send_settings_menu(screen="updates"))
		was = store.get("bot.check_updates")
		call = phone.call("settingsToggle|check_updates", phone.last)
		dcb.button_controller(call)
		dcb.button_controller(call)
		assert store.get("bot.check_updates") != was
		store.set("bot.check_updates", was)


def test_an_update_found_while_muted_is_said_when_the_mute_ends():
	"""The next check took it for announced already, and it was never said."""
	web, me = tb._container("web", "running"), tb._container("bot", "running")
	pending = [[dcb.make_ref(HOST, me.id), "bot"], [dcb.make_ref(HOST, web.id), "web"]]
	original = dcb.pending_updates, dcb.is_own_container
	dcb.pending_updates, dcb.is_own_container = (lambda: pending), lambda host_id=None, container_id=None, name=None: name == "bot"
	try:
		with Phone() as phone:
			store.state_set("mute_until", time.time() + 600)
			dcb.DockerUpdateMonitor()._announce(pending[1:], True)
			assert not phone.screen
			store.state_set("mute_until", 0)
			dcb.say_what_was_kept()
			said = [phone.reads(message_id) for message_id in sorted(phone.screen)]
			assert len(said) == 2 and "web" in said[0] and "bot" not in said[0] and "bot" in said[1], said
			assert f"toggleUpdate|{pending[1][0]}" in phone.data(min(phone.screen)) and f"confirmUpdate|{pending[0][0]}" in phone.data()
			dcb.say_what_was_kept()
			assert len(phone.screen) == 2, "una sola vez"
	finally:
		dcb.pending_updates, dcb.is_own_container = original
		store.state_set("mute_until", 0)
		store.state_set("updates_unannounced", False)


def test_muting_until_eight_is_until_eight_when_the_clock_changes():
	saved = os.environ.get("TZ")
	os.environ["TZ"] = "Europe/Madrid"
	time.tzset()
	minutes, original = [], dcb.mute
	dcb.mute = lambda length, **kw: minutes.append(length)
	try:
		for day in (datetime(2026, 3, 28, 23), datetime(2026, 10, 24, 23), datetime(2026, 6, 1, 23)):
			assert dcb.mute_for(dcb.MUTE_UNTIL, day)
		assert minutes == [8 * 60, 10 * 60, 9 * 60], minutes
	finally:
		dcb.mute = original
		os.environ.pop("TZ") if saved is None else os.environ.__setitem__("TZ", saved)
		time.tzset()


def test_a_host_typed_on_a_phone_is_understood():
	"""It writes the first letter in capitals, and only ssh:// and tcp:// were taken."""
	assert dcb.parse_host_definition("Tcp://nas:2375") == ("nas", "tcp://nas:2375")
	assert dcb.parse_host_definition("Mi nas SSH://root@Nas") == ("Mi nas", "ssh://root@Nas")
	assert dcb.parse_host_definition("ssh://root@[fd7a:115c::5]:22") == ("fd7a:115c::5", "ssh://root@[fd7a:115c::5]:22")
	assert dcb.parse_host_definition("nas") == (None, None)


# ============================================================================
# HOSTS THAT ARE NOT IN USE, AND WHOLE PROJECTS
# ============================================================================

def test_the_buttons_of_a_paused_host_do_nothing_on_it():
	"""
	Paused from /settings, a host is asked nothing; but the messages from
	before went on stopping its containers. And one that is down or was
	removed answered that the project did not exist, or that no port was free.
	"""
	nas = _Machine(("web", "running", ""), ("app", "running", "m"), ("db", "running", "m"))
	paused = plain(text("host_not_in_use", "nas", text("host_paused")))
	with _Machines(local=_Machine(("dns", "running", "")), nas=nas) as phone:
		menus = []
		for command, presses in (("/stop", ("web", "app", text("button_stop_project"))), ("/ports", ("🎲",)), ("/prune", (text("button_networks"),))):
			phone.screen.clear()
			_ordered(command)
			phone.press(next(data for data in phone.data() if data.endswith("|h_nas") or data == "portsHost|h_nas"))
			menus += [(phone.last, phone.message(phone.last), press) for press in presses]
		assert dcb.host_registry.set_paused("h_nas", True)
		for gone in (False, True):
			if gone:
				assert dcb.host_registry.remove_host("h_nas")
				paused = plain(text("host_not_in_use", text("host_unknown"), text("host_removed")))
			for message_id, message, label in menus:
				phone.screen.clear()
				dcb._left_messages.clear()
				phone.screen[message_id] = {"text": None, "markup": None, "blocks": message.json["rich_message"]["blocks"]}
				shown = buttons.plain_markup(buttons.message_html(message), buttons.message_markup(message))
				data = next(b.callback_data for row in shown.keyboard for b in row if label in b.text)
				dcb.button_controller(phone.call(data, message_id))
				assert paused in [phone.reads(m) for m in phone.screen], (gone, label, [phone.reads(m) for m in phone.screen])
		assert not nas.stopped


def test_a_whole_project_is_all_of_its_containers():
	"""It stopped one replica of three and said it was done; and starting it ran again whatever a `compose run` had left."""
	machine = _Machine(("m-web-1", "running", "m/web"), ("m-web-2", "running", "m/web"), ("m-web-3", "running", "m/web"),
						("m-db-1", "running", "m/db"), ("m-db-run-1a2b", "exited", "m/db"), ("m-web-run-3c4d", "running", "m/web"))
	for entry, one_off in zip(machine.entries, ("False",) * 4 + ("True",) * 2):
		entry["Labels"]["com.docker.compose.oneoff"] = one_off
		if entry["Names"][0].startswith("/m-web"):
			entry["Labels"]["com.docker.compose.depends_on"] = "db:service_started:false"
	names = lambda ids: sorted(entry["Names"][0].lstrip("/") for entry in machine.entries if entry["Id"] in ids)
	services = ["m-db-1", "m-web-1", "m-web-2", "m-web-3"]
	started = []
	start = machine.start
	machine.start = lambda container_id, **kw: started.append(container_id) or start(container_id)
	with _Machines(local=machine):
		assert sorted(dcb.stop_compose_project("m", HOST)) == services and names(machine.stopped) == services
		assert sorted(dcb.run_compose_project("m", HOST)) == services
		assert names(started) == services and names(started[:1]) == ["m-db-1"], "la base de datos, primero"
		manager = dcb.manager(HOST).compose_manager
		dependents = manager.get_transitive_dependents(dcb.project_on(HOST, "m").containers, "db")
		assert [container.name for container in dependents] == services[1:]


def test_a_project_is_stopped_before_it_is_deleted():
	"""Its containers were killed on the spot, a database among them, while one deleted on its own was given time to close."""
	done = []
	containers = [tb._container(name, status) for name, status in (("db", "running"), ("web", "running"), ("job", "exited"))]
	containers[1].labels = {"com.docker.compose.service": "web", "com.docker.compose.depends_on": "db:service_started:false"}
	containers[0].labels = {"com.docker.compose.service": "db"}
	for container in containers:
		container.stop.side_effect = lambda name=container.name, **kw: done.append(("stop", name))
		container.remove.side_effect = lambda name=container.name, **kw: done.append(("remove", name))
	tb._with_hosts([tb.HOST_FIXTURE[0]], unreachable=())
	original, dcb.DockerManager.get_project_info = dcb.DockerManager.get_project_info, lambda self, name: ComposeProjectInfo(name, containers)
	try:
		with Phone() as phone:
			dcb.delete_compose_project("m", HOST)
		assert done == [("remove", "job"), ("stop", "web"), ("remove", "web"), ("stop", "db"), ("remove", "db")], done
	finally:
		dcb.DockerManager.get_project_info = original
		tb._restore_hosts()


def test_a_double_tap_restarts_once_and_a_failure_can_be_tried_again():
	restarted = []
	machine = _Machine(("web", "running", ""), ("dns", "running", ""))
	machine.restart = lambda container_id, **kw: restarted.append(container_id)
	with _Machines(local=machine) as phone:
		_ordered("/restart")
		call = phone.call(next(data for data in phone.data() if data.startswith("restart|")), phone.menu)
		dcb.button_controller(call)
		dcb.button_controller(call)
		assert len(restarted) == 1, restarted

		def fails(container_id, **kw):
			restarted.append(container_id)
			raise RuntimeError("no space left on device")
		machine.restart = fails
		phone.tap("web")
		phone.tap("web")
		assert len(restarted) == 3, restarted


# ============================================================================
# WHAT IS SHOWN OF A CONTAINER
# ============================================================================

def test_a_last_line_that_does_not_fit_is_still_shown():
	"""A line of JSON longer than the message left /logs blank: it was cut at the newline it ended with."""
	assert formatting.telegram_tail("antes\n" + "x" * 50 + "\n", 20) == "x" * 19 + "\n"
	assert formatting.telegram_tail("antes\n" + "x" * 5 + "\nfin\n", 10) == "xxxxx\nfin\n"
	assert formatting.telegram_tail("primera\nsegunda\n", 12) == "segunda\n"


def test_terminal_colours_are_not_shown():
	machine = _Machine(("web", "running", ""))
	machine.logs = lambda *a, **kw: b"\x1b[32mINFO\x1b[0m todo bien\n"
	with _Machines(local=machine) as phone:
		_ordered("/logs web")
		assert "INFO todo bien" in phone.reads(phone.menu) and "[32m" not in phone.reads(phone.menu), phone.reads(phone.menu)
		dcb._send_exec_result(dcb.make_ref(HOST, "abc12"), "web", "ls", ("\x1b[1;34mbin\x1b[0m\n", 0))
		assert "bin" in phone.reads() and "[1;34m" not in phone.reads(), phone.reads()


def test_info_keeps_the_moment_and_only_the_health_of_what_runs():
	"""Pressing one of its buttons a day later moved "since" a day forward, and one stopped on purpose read as unhealthy."""
	owner = MagicMock(host_id=HOST)
	owner.compose_manager = dcb.ComposeProjectManager(MagicMock())
	container = tb._container("db", "running")
	replica = lambda n: MagicMock(id=str(n) * 64, attrs={"Names": [f"/web-{n}"], "Labels": {
		"com.docker.compose.project": "m", "com.docker.compose.service": "web", "com.docker.compose.depends_on": "db:service_started:false"}})
	owner.client.containers.list.return_value = [replica(1), replica(2)]
	container.attrs = {"Created": "2026-12-25T10:00:00Z", "State": {"StartedAt": "2026-12-25T10:00:00Z", "FinishedAt": "2026-12-26T10:00:00Z",
						"Health": {"Status": "unhealthy"}}, "HostConfig": {"PortBindings": {"80/tcp": [{"HostPort": ""}]}},
						"NetworkSettings": {"Ports": {"80/tcp": [{"HostIp": "0.0.0.0", "HostPort": "32768"}]}},
						"Config": {"Image": "x", "Labels": {"com.docker.compose.project": "m", "com.docker.compose.service": "db"}}}
	info = dcb.gather_container_info(owner, container)
	assert info["since_at"] == datetime.fromisoformat("2026-12-25T10:00:00+00:00").timestamp() and info["health"] == "unhealthy"
	assert info["ports"] == ["32768 → 80/tcp"] and info["dependents"] == ["web"], info
	container.status, container.attrs["NetworkSettings"] = "exited", {"Ports": {}}
	info = dcb.gather_container_info(owner, container)
	assert info["health"] is None and info["ports"] == [] and info["since_at"] == datetime.fromisoformat("2026-12-26T10:00:00+00:00").timestamp()


def test_an_old_docker_says_that_named_volumes_go_too():
	"""The question said they were left alone, over a list with one of them in it."""
	for version, key in (("1.41", "confirm_prune_volumes_named"), ("1.42", "confirm_prune_volumes")):
		owner = dcb.DockerManager.__new__(dcb.DockerManager)
		owner.host_id, owner.client = HOST, MagicMock()
		owner.client.api._version = version
		original, dcb.manager = dcb.manager, lambda host_id=None: owner
		try:
			for preview in (dcb.Unused(["datos"], 1), None):
				owner.prune_preview = lambda kind: preview
				with Phone() as phone:
					dcb.set_reply_context(ADMIN)
					dcb.confirm_prune("volumes", HOST)
					dcb.clear_reply_context()
					assert plain(text(key).split("\n")[1]) in phone.reads(), (version, phone.reads())
		finally:
			dcb.manager = original


def test_a_check_that_could_not_look_does_not_say_all_is_up_to_date():
	"""With the registry down it said so, over a second message naming what it had not been able to check."""
	original = dcb.hosts_with_containers, dcb._check_each, dcb.say_all_updated
	said = []
	dcb.hosts_with_containers = lambda *a, **kw: []
	dcb.say_all_updated = lambda back=None: said.append("todo al día")
	try:
		for failed in (["web"], []):
			dcb._check_each = lambda items, progress, loading: ([], failed)
			said.clear()
			with Phone() as phone:
				dcb.set_reply_context(ADMIN)
				dcb.check_all_updates()
				dcb.clear_reply_context()
				deadline = time.time() + 5
				while dcb._checking_all.locked() and time.time() < deadline:
					time.sleep(0.01)
				assert (said == []) == bool(failed), said
				assert any("web" in phone.reads(message_id) for message_id in phone.screen) == bool(failed)
	finally:
		dcb.hosts_with_containers, dcb._check_each, dcb.say_all_updated = original



# ============================================================================
# BUTTONS IN A TEXT
# ============================================================================

IN_A_TEXT = "\n".join((
	formatting.title(f"📦 {buttons.link('a <b> & \"c\"', 'open|1')}", 3), formatting.bullets([f"🟢 {buttons.link('web', 'open|2')} ⬆️", "db"]),
	formatting.table([("80", buttons.link("web", "open|2"))]),
	buttons.rows([buttons.state_button("Sí", True, "a|1"), buttons.disabled_button("1/2"), buttons.copy_button("copiar", "x:<1>")], 2, about="nas <1>"),
	formatting.folded("Imagen", "nginx\n" + buttons.row([buttons.copy_button("copiar", "nginx")])), "<hr/>"))


def test_buttons_in_a_text_are_read_back_where_they_were():
	once = buttons.rich_html(IN_A_TEXT, _keyboard([("Cerrar", "cerrar")]))
	blocks = Rich(once).blocks
	assert [block["type"] for block in blocks] == [
		"heading", "list", "table", "buttons", "buttons", "details", "divider", "buttons"], blocks
	handed = received(blocks)
	assert buttons.rich_html(buttons.message_html(handed), buttons.message_markup(handed)) == once, buttons.message_html(handed)
	# Under the text, only the ones with nothing after them.
	assert harness.keyboard_callbacks(buttons.message_markup(handed)) == ["cerrar"]
	assert buttons.message_callbacks(handed) == ["open|1", "open|2", "open|2", "a|1", "cerrar"]


def test_where_there_are_no_blocks_the_names_are_names_and_the_rows_go_under():
	tb._assert_telegram_html(IN_A_TEXT)
	shown = buttons.plain_html(IN_A_TEXT)
	assert "tg-button" not in shown and shown.startswith("<b>📦 a &lt;b&gt; &amp;") and "80: web" in shown, shown
	markup = buttons.plain_markup(IN_A_TEXT, _keyboard([("Cerrar", "cerrar")]))
	assert harness.keyboard_labels(markup) == ["nas <1> · Sí", "nas <1> · 1/2", "nas <1> · copiar", "copiar", "Cerrar"]
	assert markup.keyboard[1][0].disabled and markup.keyboard[2][0].copy_text.text == "x:<1>", markup.keyboard
	# Never more than Telegram takes there, and never without the ones to get out.
	many = buttons.rows([buttons.state_button(str(n), True, f"a|{n}") for n in range(150)], 3)
	kept = harness.keyboard_callbacks(buttons.plain_markup(many, _keyboard([("Cerrar", "cerrar")])))
	assert len(kept) <= 100 and kept[-1] == "cerrar", len(kept)
	assert buttons.plain_markup("sin botones", None) is None


def test_what_a_button_sends_does_not_make_a_text_longer():
	assert buttons.length(buttons.link("web", "open|h_local:abc12")) == len("web")
	said = f"🔴 <b>{buttons.link('a&<b>', 'open|1')}</b> {buttons.row([dcb.InlineKeyboardButton('Logs', callback_data='open|3')])}"
	assert [buttons.link_text(said, f"open|{n}") for n in (1, 3, 4)] == ["a&<b>", None, None]
	# With more than one it is a list, which can say the service.
	assert buttons.link_text(f"{said} {buttons.link('web', 'open|2')}", "open|1") is None
	assert buttons.link_text(None, "open|1") is None
	names = "\n".join(buttons.link(f"contenedor-{n:03d}", f"open|h_local:{n:05x}") for n in range(200))
	assert len(names) > 3 * dcb.MESSAGE_SPLIT_BUDGET and len(dcb.split_for_telegram(names)) == 1


def _refs(phone, name, host=HOST):
	"""What tapping a container's name sends."""
	number = next(n for n, data in enumerate(phone.machines[host].entries, 1) if data["Names"] == [f"/{name}"])
	return f"open|{host}:{(f'{number:02x}' * 32)[:dcb.CONTAINER_ID_LENGTH]}"


def test_a_name_in_list_opens_its_info_and_back_shows_the_list_as_it_is_by_then():
	with _Machines(local=_Machine(("web", "running", ""), ("dns", "running", ""))) as phone:
		_ordered("/list")
		listed = phone.last
		assert f"{text('start_running')}: 2" in phone.reads()
		phone.press(_refs(phone, "web"))
		assert list(phone.screen) == [listed] and phone.reads().startswith("🟢 web"), phone.reads()
		phone.press(f"act|stop|{_refs(phone, 'web')[5:]}")
		phone.press("infoBack", listed)
		assert f"{text('start_running')}: 1" in phone.reads(listed) and "🔴 web" in phone.reads(listed), phone.reads(listed)
		assert phone.data(listed)[-1] == "cerrar"


def test_a_name_tapped_twice_opens_once():
	with _Machines(local=_Machine(("web", "running", ""))) as phone:
		_ordered("/list")
		listed = phone.last
		call = phone.call(_refs(phone, "web"), listed)
		dcb.button_controller(call)
		phone.log.clear()
		dcb.button_controller(call)
		assert phone.log == [] and dcb.screen_trail(ADMIN, listed)[0] == ["list"], phone.log


def test_the_way_back_goes_through_every_container_it_came_by():
	"""From one to the one it depends on, to its log, and all the way back to the list."""
	machine = _Machine(("app-web-1", "running", "app/web"), ("app-db-1", "running", "app/db"), ("dns", "running", ""))
	machine.entries[0]["Labels"]["com.docker.compose.depends_on"] = "db:service_started:false"
	with _Machines(local=machine) as phone:
		_ordered("/list")
		web, db = _refs(phone, "app-web-1"), _refs(phone, "app-db-1")
		phone.press(web)
		assert db in phone.data() and web not in phone.data(), phone.data()
		phone.press(db)
		assert phone.reads().startswith("🟢 app-db-1") and web in phone.data(), "y dependen de él"
		phone.press(f"infoLogs|{db[5:]}")
		phone.press(f"info|{db[5:]}")
		assert phone.reads().startswith("🟢 app-db-1"), phone.reads()
		phone.press("infoBack")
		assert phone.reads().startswith("🟢 app-web-1"), phone.reads()
		phone.press("infoBack")
		assert phone.reads().startswith("📊"), phone.reads()
		assert len(phone.screen) == 1


def test_picked_from_the_list_of_containers_it_goes_back_to_it():
	with _Machines(local=_Machine(("web", "running", ""), ("dns", "running", ""))) as phone:
		_ordered("/list")
		phone.press(_refs(phone, "web"))
		_ordered("/info")
		phone.press(f"info|{_refs(phone, 'dns')[5:]}")
		phone.press("infoBack")
		assert phone.shows() and "🟢 dns" in phone.labels(), phone.labels()


def test_a_project_in_list_opens_what_is_known_of_it_and_its_services():
	with _Machines(local=_Machine(("m-app-1", "running", "m/app"), ("m-db-1", "running", "m/db"))) as phone:
		_ordered("/list")
		project = next(data for data in phone.data() if data.startswith("openProject|"))
		phone.press(project)
		assert phone.reads().startswith("📦 m") and phone.data()[-2:] == ["infoBack", "cerrar"], phone.reads()
		phone.press(_refs(phone, "m-app-1"))
		assert phone.reads().startswith("🟢 m-app-1")
		phone.press("infoBack")
		assert phone.reads().startswith("📦 m"), phone.reads()
		phone.press("infoBack")
		assert project in phone.data(), phone.data()

		# From /info it was already there, and goes back to its list.
		phone.screen.clear()
		_ordered("/info")
		phone.press(project)
		phone.press(_refs(phone, "m-db-1"))
		phone.press("infoBack")
		assert phone.reads().startswith("📦 m"), phone.reads()
		phone.press("infoBack")
		assert [fold[0] for fold in _folds(phone)] == ["📦 m (2)"], phone.reads()


def test_a_list_in_several_messages_stays_and_what_a_name_opens_goes_below():
	"""Painted on one of its pieces, it left a hole in the list."""
	with _Machines(local=_Machine(*((f"contenedor-con-nombre-{n:03d}", "running", "") for n in range(200)))) as phone:
		_ordered("/list")
		pieces = sorted(phone.screen)
		assert len(pieces) > 1
		before = dict(phone.screen)
		phone.press(next(data for data in phone.data(pieces[0]) if data.startswith("open|")), pieces[0])
		assert {piece: phone.screen[piece] for piece in pieces} == before and phone.last not in pieces
		assert "infoBack" in phone.data() and not phone.rang[phone.last]
		phone.press("cerrar")
		phone.press("cerrar", pieces[-1])
		assert not phone.screen


def test_from_start_a_name_and_its_way_back_keep_the_way_to_start():
	with _Machines(local=_Machine(("web", "running", ""), ("dns", "exited", ""))) as phone:
		dcb.set_reply_context(ADMIN)
		dcb.send_start_menu()
		dcb.clear_reply_context()
		menu = phone.last
		# The ones stopped are the ones that can be started.
		phone.press("startCommand|run")
		assert "🔴 dns" in phone.labels(menu), phone.labels(menu)
		phone.press(phone.data(menu)[-2])
		for data in (f"startCategory|{dcb.start_origin_for('list')}", "startCommand|list"):
			if data in phone.data(menu):
				phone.press(data)
		back = phone.data(menu)[-2]
		assert back.startswith("start"), phone.data(menu)
		phone.press(_refs(phone, "web"))
		phone.press("infoBack")
		assert list(phone.screen) == [menu] and phone.data(menu)[-2:] == [back, "cerrar"], phone.data(menu)


def test_what_start_counts_opens_what_it_counts():
	with _Machines(local=_Machine(("web", "running", ""), ("db", "paused", ""), ("dns", "exited", "")), nas=_Machine(("plex", "running", ""))) as phone:
		_ordered("/start")
		menu = phone.last
		counted = [data for data in phone.data() if data.startswith("start")][:5]
		assert counted == ["startCommand|list", "startCommand|stop", "startCommand|run", "startCommand|run", "startHosts"], phone.data()
		# The hosts are in /settings, but it goes back to where it came from.
		phone.press("startHosts")
		assert phone.last == menu and "settingsHost|h_nas" in phone.data(), phone.data()
		assert phone.data()[-2:] == ["startMenu", "cerrar"], phone.data()
		phone.press("settingsHost|h_nas")
		phone.press("settingsHosts")
		assert phone.data()[-2:] == ["startMenu", "cerrar"], phone.data()
		phone.press("startMenu")
		assert phone.last == menu and "startHosts" in phone.data(), phone.data()


def test_what_is_said_of_a_container_opens_it():
	"""What was done with one, by hand: the message stays, and its /info goes below."""
	with _Machines(local=_Machine(("web", "running", ""), ("dns", "exited", ""))) as phone:
		for action, name, key in ((dcb.run, "web", "already_running"), (dcb.stop, "dns", "already_stopped"), (dcb.restart, "web", "restarted_container")):
			ref = _refs(phone, name).split("|")[1]
			dcb.set_reply_context(ADMIN)
			action(ref, name)
			dcb.clear_reply_context()
			said = next(message_id for message_id in sorted(phone.screen, reverse=True) if phone.reads(message_id) == plain(text(key, name)))
			assert phone.data(said) == [f"open|{ref}"], (key, phone.data(said))
			phone.press(f"open|{ref}", said)
			assert phone.reads(said) == plain(text(key, name)) and name in phone.reads() and phone.last > said, phone.screen
			phone.press("infoBack")
			assert said in phone.screen, "queda lo que se dijo"


def test_a_notice_opens_the_container_there_is_now_and_keeps_nothing():
	"""Recreated since, as in every update: its id is another. And without a file for each notice, which a job run each minute left by the thousand."""
	machine = _Machine(("web", "running", ""), ("dns", "running", ""))
	with _Machines(local=machine) as phone:
		monitor = dcb.DockerEventMonitor(HOST)
		kept = lambda: len(os.listdir(dcb._cache_dir()))
		told = lambda name, container_id: monitor._handle_event({"Type": "container", "Action": "start", "Actor": {"ID": container_id, "Attributes": {"name": name}}})
		told("web", "abc" * 20)
		before = kept()
		for _ in range(5):
			told("web", "abc" * 20)
			told("borrado", "def" * 20)
		assert kept() == before, "un aviso no guarda nada"
		notice = phone.last - 1
		assert phone.data(notice) == [f"open|{HOST}:abcab"], phone.data(notice)
		phone.press(f"open|{HOST}:abcab", notice)
		assert phone.reads().startswith("🟢 web"), phone.reads()
		phone.press(f"open|{HOST}:defde", notice + 1)
		assert plain(text("container_does_not_exist", "borrado")) in phone.reads(), phone.reads()


def test_what_is_said_of_a_project_opens_it():
	with _Machines(local=_Machine(("m-web", "running", "m/web"), ("m-db", "running", "m/db"))) as phone:
		for action, key in ((dcb.stop_compose_project, "project_stopped_success"), (dcb.run_compose_project, "project_started_success")):
			dcb.set_reply_context(ADMIN)
			action("m", HOST)
			dcb.clear_reply_context()
			said = next(message_id for message_id in sorted(phone.screen, reverse=True) if phone.reads(message_id) == plain(text(key, "m")))
			phone.press(next(data for data in phone.data(said) if data.startswith("openProject|")), said)
			assert phone.reads().startswith("📦 m") and said in phone.screen, phone.reads()
	assert "tg-button" not in dcb.project_result("project_deleted_success", "m", [], 2, 2), "ya no está"


def test_what_a_service_depends_on_opens_it_too():
	machine = _Machine(("m-web", "running", "m/web"), ("m-db", "running", "m/db"))
	machine.entries[0]["Labels"]["com.docker.compose.depends_on"] = "db:service_started:false,gone:service_started:false"
	with _Machines(local=machine) as phone:
		shown = dcb.manager(HOST).get_project_info_formatted("m", dcb.project_on(HOST, "m"))
		below = shown.split(text("project_dependencies"))[1]
		assert _refs(phone, "m-web") in below and _refs(phone, "m-db") in below, below
		assert "gone" in below and ">gone<" not in below, below


def test_who_has_a_port_can_be_opened_and_back_shows_the_ports():
	originals = dcb.port_manager.check_port_availability, dcb.port_manager.get_container_ports
	dcb.port_manager.get_container_ports = lambda container: ([("8080", "80/tcp")], False)
	try:
		with _Machines(local=_Machine(("web", "running", ""))) as phone:
			dcb.port_manager.check_port_availability = lambda port, manager=None: (False, "ports_used_by_container", manager.container_named("web"))
			_ordered("/ports")
			phone.press(f"checkPort|{HOST}")
			phone.type("8080")
			assert plain(text("ports_used_by_container", 8080, "web")) == phone.reads(), phone.reads()
			phone.press(_refs(phone, "web"))
			assert phone.reads().startswith("🟢 web"), phone.reads()
			phone.press("infoBack")
			assert plain(text("ports_list_header")) in phone.reads(), phone.reads()
	finally:
		dcb.port_manager.check_port_availability, dcb.port_manager.get_container_ports = originals


def test_switching_a_task_only_changes_its_button():
	"""The menu turned into "disabled", and was sent again under it."""
	add = lambda name: dcb.schedule_manager.add({"name": name, "cron": "@daily", "action": "restart", "host": HOST, "container": "web"})
	one, other = add("una"), add("otra")
	try:
		with _Machines(local=_Machine(("web", "running", ""))) as phone:
			_ordered("/start")
			phone.press("startCommand|schedule")
			menu, off, on = phone.last, f"schedMenuSwitch|{one['id']}|off", f"schedMenuSwitch|{one['id']}|on"
			before = phone.data()
			phone.press(off)
			assert phone.log == [("edit", menu)] and list(phone.screen) == [menu], phone.log
			assert phone.data() == [on if data == off else data for data in before], phone.data()
			assert not dcb.schedule_manager.get(one["id"])["enabled"] and dcb.schedule_manager.get(other["id"])["enabled"]
			phone.press(on)
			assert phone.log == [("edit", menu)] and phone.data() == before and dcb.schedule_manager.get(one["id"])["enabled"]
			# In its details too.
			phone.press(f"schedOpen|{one['id']}")
			for value, style in (("off", "success"), ("on", "danger")):
				phone.press(f"schedSwitch|{one['id']}|{value}")
				assert phone.log == [("edit", menu)] and list(phone.screen) == [menu], phone.log
				assert phone.styles()[text("schedule_button_enable" if value == "off" else "schedule_button_disable")] == style, phone.styles()
			# Deleted by someone else meanwhile: said where it was.
			dcb.schedule_manager.delete(one["id"])
			phone.press(f"schedSwitch|{one['id']}|off")
			assert list(phone.screen) == [menu] and plain(text("error_invalid_selection")) in phone.reads(), phone.screen
	finally:
		for task in (one, other):
			dcb.schedule_manager.delete(task["id"])


def test_a_menu_of_tasks_in_several_messages_is_switched_where_it_is():
	tasks = [dcb.schedule_manager.add({"name": f"tarea {n}", "cron": "@daily", "action": "mute", "minutes": 5}) for n in range(40)]
	try:
		with _Machines(local=_Machine(("web", "running", ""))) as phone:
			_ordered("/schedule")
			pieces = sorted(phone.screen)
			assert len(pieces) > 1, pieces
			for piece in (pieces[0], pieces[-1]):
				off = next(data for data in phone.data(piece) if data.startswith("schedMenuSwitch|"))
				phone.press(off, piece)
				assert sorted(phone.screen) == pieces and off.replace("|off", "|on") in phone.data(piece), phone.log
				assert {kind for kind, _message in phone.log} == {"edit"}, phone.log
			# With one task fewer it can take fewer messages: then it is sent again, whole.
			for task in tasks[1:]:
				dcb.schedule_manager.delete(task["id"])
			on = f"schedMenuSwitch|{tasks[0]['id']}|on"
			phone.press(on, pieces[0])
			assert len(phone.screen) == 1 and on.replace("|on", "|off") in phone.data(), phone.screen
	finally:
		for task in tasks:
			dcb.schedule_manager.delete(task["id"])


def test_the_container_of_a_task_opens_and_back_is_where_it_was():
	add = lambda name: dcb.schedule_manager.add({"name": f"tarea {name}", "cron": "@daily", "action": "restart", "host": HOST, "container": name})
	tasks = [add("web"), add("borrado")]
	try:
		with _Machines(local=_Machine(("web", "running", ""))) as phone:
			_ordered("/schedule")
			menu, (web, gone) = phone.last, (f"schedContainer|{task['id']}" for task in tasks)
			assert web in phone.data() and gone in phone.data(), phone.data()
			phone.press(web)
			assert phone.last == menu and phone.reads().startswith("🟢 web"), phone.reads()
			phone.press("infoBack")
			assert phone.last == menu and gone in phone.data(), phone.reads()
			# From its details, back to them.
			phone.press(f"schedOpen|{tasks[0]['id']}")
			phone.press(web)
			phone.press("infoBack")
			assert f"schedField|{tasks[0]['id']}|cron" in phone.data(), phone.data()
			# Its question does not open it: half answered, it would be lost.
			phone.press(f"schedField|{tasks[0]['id']}|container")
			assert web not in phone.data(), phone.data()
			phone.press("schedCancel")
			_ordered("/schedule")
			phone.press(gone)
			assert plain(text("container_does_not_exist", "borrado")) in phone.reads(), phone.reads()
			assert "previousScreen" in phone.data(), phone.data()
	finally:
		for task in tasks:
			dcb.schedule_manager.delete(task["id"])


def test_the_names_of_ports_open_their_container():
	original = dcb.port_manager.get_container_ports
	dcb.port_manager.get_container_ports = lambda container: ([("8080", "80/tcp")], False)
	try:
		with _Machines(local=_Machine(("web", "running", ""))) as phone:
			_ordered("/ports")
			phone.press(_refs(phone, "web"))
			assert phone.reads().startswith("🟢 web")
			phone.press("infoBack")
			assert plain(text("ports_list_header")) in phone.reads(), phone.reads()
	finally:
		dcb.port_manager.get_container_ports = original


def test_the_number_of_updates_in_list_opens_the_ones_of_that_host():
	original = dcb.update_available
	dcb.update_available = lambda container, host_id=None: container.name != "dns"
	try:
		with _Machines(local=_Machine(("web", "running", ""), ("dns", "running", "")), nas=_Machine(("plex", "running", ""), ("tele", "running", ""))) as phone:
			_ordered("/list")
			listed = phone.last
			assert [data for data in phone.data() if data.startswith("hostUpdates|")] == [f"hostUpdates|{HOST}", "hostUpdates|h_nas"]
			phone.press("hostUpdates|h_nas")
			assert listed in phone.screen and phone.last != listed, "la lista se queda"
			assert [data.split("|")[1][:5] for data in phone.data() if data.startswith("toggleUpdate|")] == ["h_nas"] * 2, phone.data()
		dcb.update_available = lambda container, host_id=None: False
		with _Machines(local=_Machine(("web", "running", ""))) as phone:
			_ordered("/list")
			assert not [data for data in phone.data() if data.startswith("hostUpdates|")], "sin ninguna no hay qué abrir"
	finally:
		dcb.update_available = original


def test_the_counts_of_list_open_the_ones_of_that_host():
	local = _Machine(("web", "running", ""), ("dns", "exited", ""), ("db", "paused", ""))
	with _Machines(local=local, nas=_Machine(("plex", "running", ""), ("tele", "running", ""))) as phone:
		_ordered("/list")
		listed = phone.last
		counted = [data for data in phone.data() if data.startswith("hostPicker|")]
		assert counted == [f"hostPicker|Stop|{HOST}", f"hostPicker|Run|{HOST}", f"hostPicker|Run|{HOST}", "hostPicker|Stop|h_nas"], counted
		phone.press("hostPicker|Stop|h_nas")
		assert listed in phone.screen and phone.last != listed, "la lista se queda"
		assert "🟢 plex" in phone.labels() and "🟢 web" not in phone.labels() and "nas" in phone.reads(), phone.labels()
		# Its own, or that there are none left: not the ones of the other.
		phone.machines[HOST].entries[1]["State"] = phone.machines[HOST].entries[2]["State"] = "running"
		phone.press(f"hostPicker|Run|{HOST}", listed)
		assert plain(text("no_containers_to_start")) in phone.reads() and "casa" in phone.reads(), phone.reads()


def test_the_bot_alone_is_not_offered_to_be_stopped():
	machine = _Machine(("bot", "running", ""))
	with _Machines(own=machine.entries[0]["Id"], local=machine) as phone:
		for command in ("/list", "/start"):
			_ordered(command)
			offered = [data for data in phone.data() if data.startswith("hostPicker|")] + phone.data().count("startCommand|stop") * ["stop"]
			assert offered == ([] if command == "/list" else ["stop"]), (command, "solo su botón de siempre", offered)


def test_a_list_of_updates_across_hosts_is_painted_again_as_it_was_sent():
	"""Its containers are in the text, so a tap paints it whole: what it says has to be what was found then."""
	versions = {"web": ("1.0", "1.1"), "plex": ("2.0", "2.1")}
	original = (dcb.update_available, dcb.store.update_versions)
	dcb.update_available = lambda container, host_id=None: True
	dcb.store.update_versions = lambda host_id, name: versions.get(name, (None, None))
	try:
		with _Machines(local=_Machine(("web", "running", "")), nas=_Machine(("plex", "running", ""))) as phone:
			_ordered("/updateall")
			said = phone.reads()
			assert "1.0 → 1.1" in said and "2.0 → 2.1" in said, said
			web, plex = (data for data in phone.data() if data.startswith("toggleUpdate|"))
			versions.clear()
			phone.press(plex)
			assert phone.reads() == said and "✅ plex" in phone.labels() and "➕ web" in phone.labels(), phone.labels()
			phone.press(web)
			assert phone.reads() == said and "✅ web" in phone.labels(), phone.labels()
	finally:
		dcb.update_available, dcb.store.update_versions = original


def test_only_what_takes_one_tap_asks_before_updating():
	"""What was ticked one by one had been chosen already, and was asked about again."""
	original = (dcb.update_available, dcb.update_containers)
	dcb.update_available = lambda container, host_id=None: True
	ran = []
	dcb.update_containers = lambda targets, missing=(): ran.append([name for _ref, name in targets])
	question = plain(text("confirm_update_all", "")).split("?")[0]
	try:
		for machines in ({"local": _Machine(("app", "running", ""), ("dns", "running", ""), ("web", "running", ""))},
							{"local": _Machine(("app", "running", ""), ("dns", "running", "")), "nas": _Machine(("web", "running", ""))}):
			ran.clear()
			with _Machines(**machines) as phone:
				pressing = lambda start: phone.press(next(data for data in phone.data() if data.startswith(start)))
				_ordered("/updateall")
				app, dns, web = (data for data in phone.data() if data.startswith("toggleUpdate|"))
				phone.press(app)
				phone.press(web)
				pressing("updateTicked|")
				assert ran == [["app", "web"]], ran

				# All of them, one by one: chosen too.
				_ordered("/updateall")
				for data in (app, dns, web):
					phone.press(data)
				pressing("updateTicked|")
				assert ran[1:] == [["app", "dns", "web"]], ran

				# In one tap it asks, and goes on asking after going back, and
				# after unticking one: the rest is still what that tap ticked.
				_ordered("/updateall")
				phone.press("toggleUpdateAll")
				for untick in (None, dns):
					if untick:
						phone.press(untick)
					pressing("confirmUpdateSelected|")
					assert question in phone.reads() and len(ran) == 2, phone.reads()
					phone.press(dcb.PREVIOUS_SCREEN)
				# Until nothing is left of it.
				for data in (app, web, app):
					phone.press(data)
				pressing("updateTicked|")
				assert ran[2:] == [["app"]], ran

				_ordered("/updateall")
				phone.press(app)
				pressing("updateEverything|")
				assert question in phone.reads() and len(ran) == 3, phone.reads()
				phone.press(dcb.PREVIOUS_SCREEN)
				pressing("updateTicked|")
				assert ran[3:] == [["app"]], "lo marcado antes de «actualizar todo»"
	finally:
		dcb.update_available, dcb.update_containers = original


def test_a_name_in_a_list_of_updates_says_what_changes_and_goes_back_to_it():
	compared = {"current_digest": "a", "new_digest": "b"}
	original = (dcb.update_available, dcb.get_image_comparison, dcb.comparison_message)
	dcb.update_available = lambda container, host_id=None: True
	dcb.get_image_comparison = lambda ref, name: compared
	dcb.comparison_message = lambda ref, name, comparison: f"cambios de {name}"
	try:
		for machines in ({"local": _Machine(("web", "running", ""), ("dns", "running", ""))},
							{"local": _Machine(("web", "running", "")), "nas": _Machine(("plex", "running", ""))}):
			with _Machines(**machines) as phone:
				_ordered("/updateall")
				ticked = next(data for data in phone.data() if data.startswith("toggleUpdate|"))
				phone.press(ticked)
				before = phone.screen[phone.last]
				phone.press(ticked.replace("toggleUpdate", "confirmUpdate"))
				assert phone.reads().startswith("cambios de "), phone.reads()
				phone.press(dcb.PREVIOUS_SCREEN)
				assert phone.screen[phone.last] == before, phone.reads()
				assert any(data.startswith("updateTicked|") for data in phone.data()), "lo marcado sigue marcado"
		# Up to date since: said with the way back, the others still wait.
		compared.update(new_digest="a", current_tag="nginx:1.27")
		with _Machines(local=_Machine(("web", "running", ""), ("dns", "running", ""))) as phone:
			_ordered("/updateall")
			phone.press(next(data for data in phone.data() if data.startswith("confirmUpdate|")))
			assert phone.data() == [dcb.PREVIOUS_SCREEN, "cerrar"], phone.data()
	finally:
		dcb.update_available, dcb.get_image_comparison, dcb.comparison_message = original


def test_a_message_too_old_to_be_deleted_keeps_its_names_and_not_its_buttons():
	with _Machines(local=_Machine(("web", "running", ""), ("dns", "running", ""))) as phone:
		_ordered("/list")
		phone.old.add(phone.last)
		phone.press("cerrar")
		assert "web" in phone.reads() and not phone.data(), phone.data()


def test_a_list_of_updates_that_expired_has_nothing_left_to_press():
	original = dcb.update_available
	dcb.update_available = lambda container, host_id=None: True
	try:
		with _Machines(local=_Machine(("web", "running", "")), nas=_Machine(("plex", "running", ""))) as phone:
			_ordered("/updateall")
			dcb.clear_update_data(ADMIN, phone.last)
			phone.press(next(data for data in phone.data() if data.startswith("toggleUpdate|")))
			assert "plex" in phone.reads() and not phone.data(), phone.data()
	finally:
		dcb.update_available = original


def test_the_page_counter_only_says_the_page():
	assert [button.text for button in buttons.page_row(1, 3, str)] == ["◀️", "2/3", "▶️"]
	assert [(button.callback_data, bool(button.disabled)) for button in buttons.page_row(0, 2, str)] == [(None, True), ("1", False)]
	with _Machines(local=_Machine(*((f"c{n:03d}", "running", "") for n in range(100)))) as phone:
		_ordered("/restart")
		assert "1/2" in phone.labels() and "pickPage|Restart|h_local|1" in phone.data(), phone.labels()
		assert not any(data.startswith("pickPage|") and data.endswith("|0") for data in phone.data()), phone.data()


def test_a_compose_is_shown_as_yaml():
	shown = '<pre><code class="language-yaml">a: "&lt;1&gt;"\n  b: 2</code></pre>'
	for screen in (shown, formatting.folded("docker-compose", shown)):
		once = buttons.rich_html(screen)
		blocks = Rich(once).blocks
		block = blocks[0]["blocks"][0] if blocks[0]["type"] == "details" else blocks[0]
		assert block["type"] == "pre" and block["language"] == "yaml", block
		assert buttons.rich_html(buttons.message_html(received(blocks))) == once, buttons.message_html(received(blocks))


def test_the_image_is_copied_from_where_it_is_read():
	info = {"name": "web", "status": "running", "image": "ghcr.io/dgongut/algo:1.0", "short_id": "abc12"}
	folded = next(block for block in Rich(buttons.rich_html(formatting.render_container_info(info))).blocks if block["type"] == "details")
	assert folded["blocks"][-1] == {"type": "buttons", "buttons": [
		{"text": text("button_copy_image"), "copy_text": {"text": "ghcr.io/dgongut/algo:1.0"}}]}, folded
	assert not [button for row in dcb.info_markup("h_local:abc12", False, False, None).keyboard for button in row if button.copy_text]
	# What Telegram would refuse has no button.
	assert "tg-button-row" not in formatting.render_container_info(dict(info, image="y" * 300))


def test_a_service_with_replicas_is_only_a_name():
	"""Nothing says which of them would be opened."""
	info = {"name": "web", "status": "running", "image": "a", "short_id": "abc12", "compose_project": "m", "compose_service": "web",
			"depends_on": ["db", "worker"], "refs": {"services": {"db": ["h_local:01010", "m-db-1"]}, "containers": {}}}
	shown = formatting.render_container_info(info)
	assert buttons.link("db", "open|h_local:01010") in shown and "worker" in shown and "worker</tg-button>" not in shown, shown


# ----------------------------------------------------------------------------
# What happens while a screen is open
# ----------------------------------------------------------------------------

@contextlib.contextmanager
def _silent(host):
	"""That host does not answer."""
	registry = dcb.host_registry
	original = registry.client, registry.status_snapshot

	def client(host_id):
		if host_id == host:
			raise registry.HostUnavailable(host_id, "connection refused")
		return original[0](host_id)
	registry.client = client
	registry.status_snapshot = lambda *a, **kw: {**original[1](*a, **kw), host: (False, "connection refused")}
	dcb.forget_managers()
	try:
		yield
	finally:
		registry.client, registry.status_snapshot = original
		dcb.forget_managers()


def _recreated(machine, name):
	"""As `docker compose up` leaves it: another id under the same name."""
	entry = next(data for data in machine.entries if data["Names"] == [f"/{name}"])
	entry["Id"] = f"{int(entry['Id'][:2], 16) + 0x70:02x}" * 32


def _web_and_db():
	machine = _Machine(("m-web-1", "running", "m/web"), ("m-db-1", "running", "m/db"))
	machine.entries[0]["Labels"]["com.docker.compose.depends_on"] = "db:service_started:false"
	return machine


def test_what_ends_late_is_not_painted_over_another_screen():
	"""
	The /info of a container that took seconds to stop came back over the list
	its Back had returned to. And its buttons went under another's /info: the
	one that stops it would have stopped the wrong one.
	"""
	with _Machines(local=_web_and_db()) as phone:
		original = dcb.stop, dcb.find_container
		web, db = (_refs(phone, name) for name in ("m-web-1", "m-db-1"))
		_ordered("/list")
		screen = phone.last
		try:
			for leaves, now in (("infoBack", "📊"), (db, "🟢 m-db-1"), (f"infoLogs|{web[5:]}", "📃")):
				phone.press(web, screen)
				def stop(ref, name, *a, **kw):
					phone.press(leaves, screen)
				dcb.stop = stop
				phone.press(f"act|stop|{web[5:]}", screen)
				assert phone.reads(screen).startswith(now), (leaves, phone.reads(screen))
				while "infoBack" in phone.data(screen) or f"info|{web[5:]}" in phone.data(screen):
					phone.press("infoBack" if "infoBack" in phone.data(screen) else f"info|{web[5:]}", screen)

			phone.press(web, screen)
			def find(ref):
				dcb.find_container = original[1]
				phone.press(db, screen)
				return original[1](ref)
			dcb.find_container = find
			phone.press(f"infoSetUpdates|a|{web[5:]}", screen)
			assert phone.reads(screen).startswith("🟢 m-db-1"), phone.reads(screen)
			assert f"act|stop|{db[5:]}" in phone.data(screen) and f"act|stop|{web[5:]}" not in phone.data(screen), phone.data(screen)
		finally:
			dcb.stop, dcb.find_container = original
			store.forget_container_settings(HOST, "m-web-1")


def test_info_goes_on_being_painted_after_a_question_on_it():
	with _Machines(local=_Machine(("web", "running", ""))) as phone:
		_ordered("/list")
		screen, web = phone.last, _refs(phone, "web")
		phone.press(web)
		dcb.set_reply_context(ADMIN)
		dcb.note_pressed_message(phone.call("infoBack", screen).message)
		dcb.leave_message(screen)
		dcb.send_message(message="…")
		dcb.leave_message(screen)
		dcb.send_message(message="¿seguro?", reply_markup=dcb.create_confirm_keyboard("cerrar"))
		dcb.clear_reply_context()
		phone.press(dcb.PREVIOUS_SCREEN)
		phone.press(f"act|stop|{web[5:]}", screen)
		assert phone.reads(screen).startswith("🔴 web") and f"act|run|{web[5:]}" in phone.data(screen), phone.reads(screen)
		# With nothing kept of it, a week later, its buttons are still repainted.
		dcb.delete_cache_item(dcb._info_key(ADMIN, screen))
		phone.press(f"infoSetNotifications|p|{web[5:]}", screen)
		assert f"infoSetNotifications|q|{web[5:]}" in phone.data(screen), phone.data(screen)
		store.forget_container_settings(HOST, "web")


def test_a_container_gone_does_not_take_the_list_of_updates_with_it():
	"""Opened from /start, tapping its name went back to /start, ticks and all."""
	original = dcb.update_available
	dcb.update_available = lambda container, host_id=None: True
	try:
		with _Machines(local=_Machine(("old", "running", ""), ("web", "running", ""))) as phone:
			_ordered("/updateall")
			listed = phone.last
			old, web = (data for data in phone.data() if data.startswith("toggleUpdate|"))
			phone.press(web)
			phone.machines[HOST].entries.pop(0)
			phone.press(old.replace("toggleUpdate", "confirmUpdate"))
			assert plain(text("container_does_not_exist", "old")) in phone.reads(listed), phone.reads(listed)
			phone.press(dcb.PREVIOUS_SCREEN, listed)
			assert "✅ web" in phone.labels(listed), phone.labels(listed)
	finally:
		dcb.update_available = original


def test_a_service_recreated_meanwhile_is_still_found():
	"""It said that an id did not exist, with the container running."""
	with _Machines(local=_web_and_db()) as phone:
		_ordered("/list")
		phone.press(next(data for data in phone.data() if data.startswith("openProject|")))
		web, db = _refs(phone, "m-web-1"), _refs(phone, "m-db-1")
		phone.press(web)
		phone.press("infoBack")
		_recreated(phone.machines[HOST], "m-db-1")
		phone.press(db)
		assert phone.reads().startswith("🟢 m-db-1"), phone.reads()

		# From the /info that names it too, painted again since.
		phone.press("infoBack")
		phone.press(web)
		screen = phone.last
		phone.press(f"act|restart|{web[5:]}", screen)
		named = next(data for data in phone.data(screen) if data.startswith("open|"))
		_recreated(phone.machines[HOST], "m-db-1")
		phone.press(named, screen)
		assert phone.reads(screen).startswith("🟢 m-db-1"), phone.reads(screen)


def test_back_to_a_container_that_is_gone_or_whose_host_is_down_says_so():
	"""It stayed on "obtaining the information of…" for good, with no button."""
	for name, why in (("caído", text("host_unreachable", "nas", "").split("\n")[0]), ("borrado", text("container_does_not_exist", "m-web-1"))):
		with _Machines(local=_Machine(("dns", "running", "")), nas=_web_and_db()) as phone:
			_ordered("/list")
			screen = phone.last
			phone.press(_refs(phone, "m-web-1", "h_nas"))
			phone.press(_refs(phone, "m-db-1", "h_nas"))
			if name == "caído":
				with _silent("h_nas"):
					phone.press("infoBack")
			else:
				phone.machines["h_nas"].entries.pop(0)
				phone.press("infoBack")
			assert plain(why) in phone.reads(screen) and "nas" in phone.reads(screen), (name, phone.reads(screen))
			assert list(phone.screen) == [screen], (name, phone.reads())
			assert len(phone.data(screen)) == 2 and phone.data(screen)[1] == "cerrar", (name, phone.data(screen))
			phone.press(phone.data(screen)[0])
			assert phone.reads(screen).startswith("🟢 m-db-1" if name == "caído" else "🖥️ casa"), (name, phone.reads(screen))


def test_the_updates_of_a_host_are_only_its_own():
	"""Down, or with none left, it showed the ones of the other hosts, without a word of why."""
	original = dcb.update_available
	left = {"h_nas": True}
	dcb.update_available = lambda container, host_id=None: left.get(host_id, True)
	try:
		with _Machines(local=_Machine(("web", "running", "")), nas=_Machine(("plex", "running", ""))) as phone:
			_ordered("/list")
			listed = phone.last
			with _silent("h_nas"):
				phone.press("hostUpdates|h_nas", listed)
			assert "nas" in phone.reads() and "web" not in phone.reads(), phone.reads()
			left["h_nas"] = False
			dcb._left_messages.clear()
			phone.press("hostUpdates|h_nas", listed)
			assert "nas" in phone.reads() and "web" not in phone.reads() and "checkAll" in phone.data(), phone.reads()
	finally:
		dcb.update_available = original


def test_a_menu_in_several_messages_keeps_its_way_to_start():
	"""It was noted on the last one, and a button of any other lost it."""
	manager = dcb.schedule_manager
	tasks = [manager.add({"name": f"tarea {n}", "cron": "@daily", "action": "mute", "minutes": 5}) for n in range(40)]
	try:
		with _Machines(local=_Machine(("web", "running", ""))) as phone:
			dcb.set_reply_context(ADMIN)
			dcb.send_start_menu()
			dcb.clear_reply_context()
			phone.press("startCommand|schedule")
			first = min(phone.screen)
			assert first != phone.last
			phone.press(next(data for data in phone.data(first) if data.startswith("schedOpen|")), first)
			phone.press("schedMenu")
			assert phone.data()[-2:] == ["startCategory|automation", "cerrar"], phone.data()[-3:]
	finally:
		for task in tasks:
			manager.delete(task["id"])


def test_back_from_what_a_list_in_several_messages_opened_leaves_the_list():
	"""It went to the containers of /info, which nobody had opened."""
	with _Machines(local=_Machine(*((f"contenedor-con-nombre-{n:03d}", "running", "") for n in range(200)), ("m-web", "running", "m/web"), ("m-db", "running", "m/db"))) as phone:
		_ordered("/list")
		pieces = sorted(phone.screen)
		opened = next((piece, data) for piece in pieces for data in phone.data(piece) if data.startswith("openProject|"))
		phone.press(opened[1], opened[0])
		phone.press(next(data for data in phone.data() if data.startswith("open|")))
		phone.press("infoBack")
		assert phone.reads().startswith("📦 m"), phone.reads()
		phone.press("infoBack")
		assert sorted(phone.screen) == pieces, "queda la lista, que es donde estaba"


def test_a_list_of_two_hosts_says_each_with_one_left_in_the_bot():
	pairs = [[dcb.make_ref(host, "abc12"), "web"] for host in (HOST, "h_nas")]
	tb._with_hosts([tb.HOST_FIXTURE[0]], unreachable=())
	try:
		shown, _markup = dcb.update_list_screen(pairs, set())
	finally:
		tb._restore_hosts()
	assert shown.count("🖥️ <b>") == 2, shown


def test_a_long_command_never_leaves_a_task_without_its_buttons():
	"""The `&` were counted as they are written, and the piece cut between the two."""
	assert buttons.length("a &amp;&lt;b&gt; <b>c</b>") == len("a &<b> <b>c</b>")
	task = dcb.schedule_manager.add({"name": "larga", "cron": "@daily", "action": "exec", "host": HOST, "container": "web",
										"command": "a && b < c; " * 300, "show_output": False})
	try:
		with _Machines(local=_Machine(("web", "running", ""))) as phone:
			_ordered("/schedule")
			assert len(phone.screen) == 1 and f"schedMenuRun|{task['id']}" in phone.data(), len(phone.screen)
			# All of it is in its own screen.
			phone.press(f"schedOpen|{task['id']}")
			assert plain("a && b < c;") * 2 in phone.reads().replace("; a", ";a"), phone.reads()[-200:]
	finally:
		dcb.schedule_manager.delete(task["id"])


def test_a_container_linked_into_another_goes_by_its_own_name():
	neighbour = MagicMock(id="1" * 64, attrs={"Names": ["/web/tor", "/tor"], "HostConfig": {"NetworkMode": "container:" + "2" * 64}})
	owner = MagicMock(host_id=HOST)
	owner.client.containers.list.return_value = [neighbour]
	container = tb._container("vpn", "running")
	container.id = "2" * 64
	container.attrs = {"Created": "2026-12-25T10:00:00Z", "State": {}, "HostConfig": {}, "Config": {"Image": "x"}, "NetworkSettings": {}}
	info = dcb.gather_container_info(owner, container)
	assert info["shared_by"] == ["tor"] and info["refs"]["containers"]["tor"][1] == "tor", info["refs"]


def test_the_replicas_of_a_service_are_told_apart_in_list():
	"""Each opens its own container now, and all of them said the same."""
	with _Machines(local=_Machine(("m-worker-1", "running", "m/worker"), ("m-worker-2", "running", "m/worker"), ("m-db-1", "running", "m/db"))) as phone:
		_ordered("/list")
		assert "🟢 db 🟢 m-worker-1 🟢 m-worker-2" in phone.reads().replace("• ", ""), phone.reads()


def test_a_slow_double_tap_does_not_run_a_task_twice():
	task = dcb.schedule_manager.add({"name": "una vez", "cron": "@daily", "action": "mute", "minutes": 5})
	ran = []
	original, dcb.mute = dcb.mute, lambda minutes, **kw: ran.append(minutes)
	try:
		with Phone() as phone:
			_ordered("/schedule")
			phone.press(f"schedMenuRun|{task['id']}")
			dcb.READING_SECONDS = 1
			phone.press(f"schedMenuRun|{task['id']}")
			assert ran == [5], ran
	finally:
		dcb.mute = original
		dcb.schedule_manager.delete(task["id"])


# ----------------------------------------------------------------------------
# Nothing is updated that was not chosen
# ----------------------------------------------------------------------------

@contextlib.contextmanager
def _updating():
	"""Everything has an update waiting. What is told to update, in order."""
	original = dcb.update_available, dcb.update_containers
	ran = []
	dcb.update_available = lambda container, host_id=None: True
	dcb.update_containers = lambda targets, missing=(): ran.append([name for _ref, name in targets])
	try:
		yield ran
	finally:
		dcb.update_available, dcb.update_containers = original


def _toggles_of(phone):
	return [data for data in phone.data() if data.startswith("toggleUpdate|")]


def test_what_is_ticked_by_another_meanwhile_is_not_updated_with_it():
	"""One taps "update selected (1)" as another marks them all: every one was updated, from a button that said one."""
	question = plain(text("confirm_update_all", "")).split("?")[0]
	with _updating() as ran, _Machines(local=_Machine(*((name, "running", "") for name in ("app", "dns", "web")))) as phone:
		for others in ("toggleUpdateAll", "toggleUpdate|"):
			_ordered("/updateall")
			app, dns, _web = _toggles_of(phone)
			before = phone.call("toggleUpdateAll", phone.last)
			phone.press(app)
			pressed = phone.call(next(data for data in phone.data() if data.startswith("updateTicked|")), phone.last)
			dcb.button_controller(before) if others == "toggleUpdateAll" else phone.press(dns)
			dcb.button_controller(pressed)
			assert ran == [] and question in phone.reads(), (others, ran, phone.reads())
			# It names them, and going back shows them ticked.
			assert "dns" in phone.reads(), phone.reads()


def test_a_list_from_before_with_everything_ticked_still_asks():
	pairs = [[dcb.make_ref(HOST, f"{n:05x}"), f"c{n}"] for n in range(3)]
	ref = lambda ticked: {"containers": pairs, "selected": {pair[0] for pair in pairs[:ticked]}}
	assert dcb.ticked_at_once(ref(3)) and not dcb.ticked_at_once(ref(2)) and not dcb.ticked_at_once(ref(0))
	dcb.write_cache_item("update_data_7_70", {**ref(3), "page": 0})
	try:
		dcb.save_update_data(7, 70, pairs, ref(3)["selected"], 1)
		code = dcb.ticked_code(ref(3)["selected"])
		assert dcb.take_update_data(7, 70, said=code, at_once=False) is None, "cambiar de página no es elegir"
	finally:
		dcb.clear_update_data(7, 70)


def test_a_slow_double_tap_on_update_all_does_not_answer_its_question():
	"""The question is painted with its yes where the button was."""
	with _updating() as ran, _Machines(local=_Machine(("app", "running", ""), ("web", "running", ""))) as phone:
		_ordered("/updateall")
		dcb.READING_SECONDS = 1
		phone.press(next(data for data in phone.data() if data.startswith("updateEverything|")))
		yes = next(data for data in phone.data() if data.startswith("updateAsked|"))
		phone.press(yes)
		assert ran == [], "contestada sin leerla"
		# And it is not lost for having been pressed too soon.
		dcb.READING_SECONDS = 0
		phone.press(yes)
		assert ran == [["app", "web"]], ran


def test_a_list_too_old_to_be_deleted_goes_back_to_what_it_said():
	"""Its message ended up saying the result, a second time."""
	original = dcb.runs_latest_image, dcb.perform_container_update, dcb.update_available
	dcb.runs_latest_image = lambda ref, name: False
	dcb.perform_container_update = lambda *a, **kw: dcb.UpdateOutcome(True, "")
	dcb.update_available = lambda container, host_id=None: True
	try:
		with _Machines(local=_Machine(("app", "running", ""), ("dns", "running", ""), ("web", "running", ""))) as phone:
			_ordered("/updateall")
			listed, said = phone.last, phone.reads()
			app, dns, _web = _toggles_of(phone)
			phone.old.add(listed)
			phone.press(app)
			phone.press(dns)
			phone.press(next(data for data in phone.data() if data.startswith("updateTicked|")))
			assert phone.reads(listed) == said and not phone.data(listed), phone.reads(listed)
			assert phone.last != listed and phone.reads().startswith(plain(text("updated_batch", 2, 2))), phone.reads()
	finally:
		dcb.runs_latest_image, dcb.perform_container_update, dcb.update_available = original


# ----------------------------------------------------------------------------
# Going back to where one was
# ----------------------------------------------------------------------------

def test_going_back_finds_the_host_and_the_project_as_they_were():
	"""With several hosts it asked for the host again, and everything was folded."""
	project = lambda: _Machine(("app", "running", "media"), ("db", "running", "media"), ("x1", "running", "otro"), ("x2", "running", "otro"))
	for several in (False, True):
		with _Machines(**({"local": project(), "nas": project()} if several else {"local": project()})) as phone:
			host = "h_nas" if several else HOST
			for command, action in (("/info", "Info"), ("/logs", "Logs"), ("/compose", "Compose")):
				phone.screen.clear()
				_ordered(command)
				if several:
					phone.press(f"pickHost|{action}|h_nas")
				phone.press(next(data for data in phone.data() if data.startswith(f"{command[1:]}|{host}:")))
				phone.press(phone.data()[-2])
				assert [fold[:2] for fold in _folds(phone)] == [("📦 media (2)", True), ("📦 otro (2)", False)], (command, _folds(phone))
				assert phone.data()[-1] == "cerrar" and (f"pickHosts|{action}" in phone.data()) is several, phone.data()
			phone.screen.clear()
			_ordered("/info")
			if several:
				phone.press("pickHost|Info|h_nas")
			phone.press([data for data in phone.data() if data.startswith("openProject|")][1])
			phone.press("infoBack")
			assert [fold[:2] for fold in _folds(phone)] == [("📦 media (2)", False), ("📦 otro (2)", True)], _folds(phone)


def test_working_on_two_projects_keeps_both_open():
	machine = _Machine(("a1", "running", "a"), ("a2", "running", "a"), ("b1", "running", "b"), ("b2", "running", "b"), ("c1", "running", "c"), ("c2", "running", "c"))
	with _Machines(local=machine) as phone:
		_ordered("/restart")
		phone.tap("a1")
		phone.tap("b1")
		assert [fold[1] for fold in _folds(phone)] == [True, True, False], _folds(phone)
		# One that could not be started at all stays open too.
		machine.stuck |= {"c1", "c2"}
		phone.press([data for data in phone.data(phone.menu) if data.startswith("restartWholeProject|")][2], phone.menu)
		assert [fold[1] for fold in _folds(phone)] == [True, True, True], _folds(phone)


def test_a_list_with_only_projects_keeps_its_way_to_start():
	"""Its buttons are in the text, and with only Close under it, it was taken for a result."""
	with _Machines(local=_Machine(("app", "running", "media"), ("db", "running", "media"))) as phone:
		dcb.set_reply_context(ADMIN)
		dcb.send_start_menu()
		dcb.clear_reply_context()
		phone.press("startCommand|logs")
		assert phone.data()[-2:] == ["startCategory|diagnose", "cerrar"]
		phone.tap("app")
		phone.press(phone.data()[-2])
		assert phone.data()[-2:] == ["startCategory|diagnose", "cerrar"], phone.data()


def test_back_from_deleting_a_project_is_the_list_it_was_in():
	with _Machines(local=_Machine(("app", "running", "media"), ("db", "running", "media"), ("web", "running", ""))) as phone:
		_ordered("/delete")
		listed = phone.reads()
		phone.press(next(data for data in phone.data() if data.startswith("confirmDeleteWholeProject|")))
		assert phone.data()[-2:] == [dcb.PREVIOUS_SCREEN, "cerrar"], phone.data()
		phone.press(dcb.PREVIOUS_SCREEN)
		assert phone.reads() == listed and _folds(phone)[0][1], _folds(phone)


def test_an_empty_project_label_is_no_project():
	entries = _Machine(("a", "running", ""), ("b", "running", ""))
	for data in entries.entries:
		data["Labels"] = {"com.docker.compose.project": ""}
	with _Machines(local=entries) as phone:
		_ordered("/stop")
		assert _folds(phone) == [] and phone.shows() == ["🟢 a", "🟢 b"], phone.labels()


# ----------------------------------------------------------------------------
# What there is to update, and how it was left
# ----------------------------------------------------------------------------

def test_start_says_how_many_updates_are_waiting():
	original = dcb.update_available
	try:
		for waiting, shown in ((lambda container, host_id=None: container.name != "dns", True), (lambda container, host_id=None: False, False)):
			dcb.update_available = waiting
			with _Machines(local=_Machine(("web", "running", ""), ("dns", "running", "")), nas=_Machine(("plex", "running", ""))) as phone:
				_ordered("/start")
				menu = phone.last
				counted = f"⬆️ {text('status_updates')} 2" if "⬆️ " in phone.reads() else None
				assert (f"⬆️ {text('status_updates')}2" in phone.reads()) is shown, (counted, phone.reads())
				if shown:
					phone.press("startCommand|updateall")
					assert phone.last == menu and len(_toggles_of(phone)) == 2, phone.data()
					assert phone.data()[-2:] == ["startCategory|updates", "cerrar"], phone.data()
	finally:
		dcb.update_available = original


def test_checkupdate_can_check_every_container():
	"""It was one at a time, or by project, and the button for all of them only in /updateall with nothing waiting."""
	was, original = store.get("bot.check_updates"), dcb.check_all_updates
	asked = []
	dcb.check_all_updates = lambda back=None: asked.append(True)
	try:
		store.set("bot.check_updates", True)
		with _Machines(local=_Machine(("web", "running", ""), ("dns", "running", ""))) as phone:
			_ordered("/checkupdate")
			assert phone.labels()[-3:] == [text("button_check_all"), text("button_back"), text("button_close")], phone.labels()
			phone.press("pickAll|CheckUpdate")
			assert asked == [True]
			_ordered("/logs")
			assert "pickAll|CheckUpdate" not in phone.data()
		with _Machines(local=_Machine(("web", "running", "")), nas=_Machine(("plex", "running", ""))) as phone:
			# Of every host: with the hosts, and not in the list of one.
			_ordered("/checkupdate")
			assert "pickAll|CheckUpdate" in phone.data()
			phone.press("pickHost|CheckUpdate|h_nas")
			assert "pickAll|CheckUpdate" not in phone.data(), phone.data()
		store.set("bot.check_updates", False)
		with _Machines(local=_Machine(("web", "running", ""))) as phone:
			_ordered("/checkupdate")
			assert "pickAll|CheckUpdate" not in phone.data(), "con la comprobación apagada no hay dónde guardarlo"
	finally:
		store.set("bot.check_updates", was)
		dcb.check_all_updates = original


def test_the_names_in_the_result_of_an_update_open_what_was_left():
	"""Below the result, which stays."""
	original = dcb.runs_latest_image, dcb.perform_container_update
	dcb.runs_latest_image = lambda ref, name: name == "dns"
	dcb.perform_container_update = lambda ref, name, **kw: dcb.UpdateOutcome(name != "falla", "", "1.0", "1.1", ref=f"{HOST}:01010" if name == "web" else None)
	targets = [(f"{HOST}:abc12", "web"), (f"{HOST}:02020", "falla"), (f"{HOST}:03030", "dns")]
	try:
		with _Machines(local=_Machine(("web", "running", ""), ("falla", "running", ""), ("dns", "running", ""))) as phone:
			dcb.set_reply_context(ADMIN)
			dcb.update_containers(targets, missing=[(HOST, "borrado")])
			dcb.clear_reply_context()
			result = phone.last
			# The one updated by the container it is now, and the one missing by none.
			assert phone.data() == [f"open|{HOST}:01010", f"open|{HOST}:02020", f"open|{HOST}:03030"], phone.data()
			assert "borrado" in phone.reads()
			said = phone.screen[result]
			phone.press(f"open|{HOST}:01010")
			assert phone.screen[result] == said and phone.reads().startswith("🟢 web"), phone.reads()
			phone.press("infoBack")
			assert phone.last == result, "queda el resultado"
	finally:
		dcb.runs_latest_image, dcb.perform_container_update = original


def test_the_screens_there_were_for_when_to_check_open_the_one_there_is():
	with Phone() as phone:
		_asked(lambda user: dcb.send_settings_menu(screen="updates"))
		menu = phone.last
		for old, unfolded in (("settingsUpdateWhen", 1), ("settingsUpdateIntervalPick", 1), ("settingsUpdateTimePick", 2)):
			dcb.button_controller(phone.call(old, menu)) if old in phone.data() else callback_registry.get(old).handler(
				callback_registry.Context(chatId=ADMIN, messageId=menu))
			assert "settingsAskInterval" in phone.data(menu) and sum(fold[1] for fold in _folds(phone, menu)) == unfolded, old


def _ticked_button(phone):
	return next(data for data in phone.data() if data.startswith("updateTicked|"))


def test_a_button_updates_the_ones_it_was_for_and_not_others_as_many():
	"""It said how many: with that one unticked and another ticked in its place, the other was updated."""
	question = plain(text("confirm_update_all", "")).split("?")[0]
	original = dcb.confirm_update
	dcb.confirm_update = lambda ref, name: dcb.send_message(message=f"¿{name}?", reply_markup=dcb.create_confirm_keyboard(f"update|{ref}"))
	try:
		with _updating() as ran, _Machines(local=_Machine(*((name, "running", "") for name in ("app", "dns", "web")))) as phone:
			_ordered("/updateall")
			app, dns, web = _toggles_of(phone)
			phone.press(app)
			pressed = phone.call(_ticked_button(phone), phone.last)
			phone.press(app)
			phone.press(dns)
			dcb.button_controller(pressed)
			assert ran == [] and phone.reads() == "¿dns?", (ran, phone.reads())

			# And the question updates the ones it named, or asks again.
			_ordered("/updateall")
			phone.press("toggleUpdateAll")
			phone.press(web)
			late = phone.call(web, phone.last)
			phone.press(next(data for data in phone.data() if data.startswith("confirmUpdateSelected|")))
			assert question in phone.reads() and "web" not in phone.reads()
			callback_registry.get("toggleUpdate").handler(callback_registry.Context(
				call=late, chatId=ADMIN, messageId=phone.last, containerId=web.split("|")[1], containerName="web"))
			yes = phone.call(f"updateAsked|{phone.last}|{dcb.ticked_code({app.split('|')[1], dns.split('|')[1]})}", phone.last)
			callback_registry.get("updateAsked").handler(callback_registry.Context(
				call=yes, chatId=ADMIN, messageId=phone.last, originalMessageId=phone.last, value=yes.data.split("|")[2]))
			assert ran == [], ran
	finally:
		dcb.confirm_update = original


def test_a_tick_while_update_all_asks_does_not_leave_the_rest_to_be_updated():
	"""It came back over the question with every other one ticked, and a tap away from being updated with no question."""
	with _updating() as ran, _Machines(local=_Machine(*((name, "running", "") for name in ("app", "dns", "web")))) as phone:
		_ordered("/updateall")
		app = _toggles_of(phone)[0]
		late = phone.call(app, phone.last)
		original = dcb.confirm_update_selected
		dcb.confirm_update_selected = lambda *a: (original(*a), dcb.button_controller(late))
		try:
			phone.press(next(data for data in phone.data() if data.startswith("updateEverything|")))
		finally:
			dcb.confirm_update_selected = original
		assert not any(data.startswith("updateTicked|") for data in phone.data()), phone.data()
		assert any(data.startswith("confirmUpdateSelected|") for data in phone.data()) and ran == [], phone.data()


def test_nothing_ticked_any_more_leaves_the_list_as_it_is():
	"""It said that it had expired, and it had not."""
	with _updating() as ran:
		for machines in ({"local": _Machine(("app", "running", ""), ("web", "running", ""))},
							{"local": _Machine(("app", "running", "")), "nas": _Machine(("web", "running", ""))}):
			with _Machines(**machines) as phone:
				_ordered("/updateall")
				before, app = phone.screen[phone.last], _toggles_of(phone)[0]
				phone.press(app)
				pressed = phone.call(_ticked_button(phone), phone.last)
				phone.press(app)
				dcb.button_controller(pressed)
				assert ran == [] and phone.screen[phone.last]["blocks"][0] == before["blocks"][0] and app in phone.data(), phone.reads()


def test_back_to_a_list_of_updates_shows_it_as_it_is_and_on_its_page():
	with _updating(), _Machines(local=_Machine(*((f"c{n:03d}", "running", "") for n in range(90)))) as phone:
		_ordered("/updateall")
		listed = phone.last
		phone.press("pageUpdate|1")
		last = _toggles_of(phone)[-1]
		phone.press(last)
		phone.press(next(data for data in phone.data() if data.startswith("updateEverything|")))
		phone.press(dcb.PREVIOUS_SCREEN)
		assert phone.last == listed and "✅ c089" in phone.labels() and "2/2" in phone.labels(), phone.labels()[-6:]
		phone.press(_ticked_button(phone))


def test_a_slow_double_tap_with_one_update_waiting_does_not_answer_either():
	original = dcb.confirm_update
	dcb.confirm_update = lambda ref, name: dcb.send_message(message=f"¿{name}?", reply_markup=dcb.create_confirm_keyboard(f"update|{ref}"))
	ran = []
	update, dcb.update_container = dcb.update_container, lambda ref, name, **kw: ran.append(name)
	try:
		with _updating(), _Machines(local=_Machine(("web", "running", ""))) as phone:
			_ordered("/updateall")
			dcb.READING_SECONDS = 1
			phone.press(next(data for data in phone.data() if data.startswith("updateEverything|")))
			yes = next(data for data in phone.data() if data.startswith("update|"))
			phone.press(yes)
			assert ran == []
			dcb.READING_SECONDS = 0
			phone.press(yes)
			assert ran == ["web"]
	finally:
		dcb.confirm_update, dcb.update_container = original, update


def test_back_to_a_host_that_is_down_does_not_show_another():
	"""With a container of the same name in it, it was easy to take for the one it came from."""
	with _Machines(local=_Machine(("web", "running", "")), nas=_Machine(("web", "running", ""))) as phone:
		_ordered("/logs")
		phone.press("pickHost|Logs|h_nas")
		phone.press(next(data for data in phone.data() if data.startswith("logs|")))
		with _silent("h_nas"):
			phone.press(phone.data()[-2])
			assert "nas" in phone.reads() and "casa" not in phone.reads() and phone.data() == [dcb.PREVIOUS_SCREEN, "cerrar"], phone.reads()


def test_the_next_check_is_known_as_soon_as_the_interval_is_back():
	was, since = store.get("bot.check_updates"), dcb._interval_since
	try:
		store.set("bot.check_updates", True)
		store.set("bot.check_update_every_hours", 4.0)
		dcb.save_update_times(["0 4 * * *"])
		dcb._interval_since = None
		dcb.check_by_interval()
		assert dcb.next_update_check() is not None and dcb._interval_since is not None
		# Chosen again, it goes on counting from when it did.
		dcb._interval_since = started = dcb.datetime.now() - dcb.timedelta(hours=1)
		dcb.check_by_interval()
		assert dcb._interval_since == started
	finally:
		dcb._interval_since = since
		store.set("bot.check_updates", was)
		store.set("bot.check_update_times", [])
	# A question left open by the version before answers on the screen there is.
	assert dcb.build_settings_screen("update_time_pick")[0] == dcb.build_settings_updates()[0]
