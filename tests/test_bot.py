"""
The bot module: settings, menus and the callback registry.

Imported once with Docker stubbed and storage in a temporary directory, then
every test runs against that instance. They share it deliberately: the module
is global state by design, and loading it is the slow part.
"""

import html
import io
import json
import os
import re
import sys
import threading
import time
import types
from unittest.mock import MagicMock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import harness

import i18n
import formatting

import callback_registry

dcb, store, _root = harness.load_bot(env={"LANGUAGE": "ES", "BUTTON_COLUMNS": "3"})
import callbacks
import commands

# What the seeding produced, captured before any test can change it: these
# tests share one module instance on purpose, so nothing that asserts on
# start-up values may read them live.
SEEDED = {
	"language": store.get("bot.language"),
	"button_columns": dcb.button_columns(),
	"host_id": dcb.LOCAL_HOST_ID,
	"telemetry": store.get("bot.telemetry"),
}


# ---------------------------------------------------------------------------
# Settings, read at the point of use
# ---------------------------------------------------------------------------

def test_settings_are_seeded_from_the_environment():
	assert SEEDED["language"] == "ES"
	assert SEEDED["button_columns"] == 3
	assert SEEDED["host_id"].startswith("h_")


def test_the_language_applies_without_a_restart():
	store.set("bot.language", "EN")
	assert dcb.get_text("starting_updates_off") == i18n.load_locale("en")["starting_updates_off"]
	store.set("bot.language", "IT")
	assert dcb.get_text("starting_updates_off") == i18n.load_locale("it")["starting_updates_off"]
	# An unsupported value falls back rather than crashing on a missing file.
	store.set("bot.language", "XX")
	assert dcb.get_text("starting_updates_off") == i18n.load_locale("es")["starting_updates_off"]
	store.set("bot.language", "ES")


def test_button_columns_are_clamped():
	"""A hand-edited file must not produce a keyboard Telegram rejects."""
	for stored, expected in ((0, 1), (99, 8), ("abc", 2), (2, 2)):
		store.set("bot.button_columns", stored)
		assert dcb.button_columns() == expected, stored
	store.set("bot.button_columns", 2)


def test_the_notification_channel_is_optional():
	store.set("bot.notification_channel", "")
	assert dcb.notification_channel() is None
	store.set("bot.notification_channel", "  -100999 ")
	assert dcb.notification_channel() == "-100999"
	store.set("bot.notification_channel", "")


def test_the_wait_between_checks_is_slept_in_steps():
	"""
	4.x slept the whole interval in one call, so shortening it only took effect
	after the current wait finished, hours later.
	"""
	original = dcb.UPDATE_CHECK_POLL_SECONDS
	dcb.UPDATE_CHECK_POLL_SECONDS = 0.02
	try:
		store.set("bot.check_updates", True)
		store.set("bot.check_update_every_hours", 0.00001)
		started = time.time()
		dcb.wait_for_next_update_check()
		assert time.time() - started < 1

		# Switching checks off ends a wait already in progress.
		store.set("bot.check_update_every_hours", 10)
		done = threading.Event()
		threading.Thread(
			target=lambda: (dcb.wait_for_next_update_check(), done.set()), daemon=True).start()
		time.sleep(0.1)
		assert not done.is_set()
		store.set("bot.check_updates", False)
		assert done.wait(2), "apagar las comprobaciones debe cortar la espera"
	finally:
		dcb.UPDATE_CHECK_POLL_SECONDS = original
		store.set("bot.check_updates", True)
		store.set("bot.check_update_every_hours", 4)


# ---------------------------------------------------------------------------
# Update status
# ---------------------------------------------------------------------------

def test_update_status_is_a_boolean():
	assert dcb.read_container_update_status("nginx:1.27", "nginx") is None
	dcb.save_container_update_status("nginx:1.27", "nginx", True)
	assert dcb.read_container_update_status("nginx:1.27", "nginx") is True
	assert dcb.read_container_update_status("nginx:1.28", "nginx") is None
	dcb.save_container_update_status("nginx:1.27", "nginx", None)
	assert dcb.read_container_update_status("nginx:1.27", "nginx") is None


def test_changing_the_language_no_longer_empties_the_cache():
	"""
	4.x stored the translated status message and detected a pending update by
	looking for the current language's wording inside it, so switching language
	silently lost every pending update.
	"""
	dcb.save_container_update_status("redis:7", "redis", True)
	store.set("bot.language", "DE")
	assert dcb.read_container_update_status("redis:7", "redis") is True
	assert dcb.update_status_text(True) == i18n.load_locale("de")["NEED_UPDATE_CONTAINER_TEXT"]
	store.set("bot.language", "ES")
	assert dcb.update_status_text(True) == i18n.load_locale("es")["NEED_UPDATE_CONTAINER_TEXT"]
	assert dcb.update_status_text(False) == i18n.load_locale("es")["UPDATED_CONTAINER_TEXT"]
	assert dcb.update_status_text(None) == ""


def test_mute_round_trips_through_the_state_file():
	assert dcb.is_muted() is False
	store.state_set("mute_until", time.time() + 600)
	assert dcb.is_muted() is True
	store.state_set("mute_until", 0)
	assert dcb.is_muted() is False


# ---------------------------------------------------------------------------
# The settings menu
# ---------------------------------------------------------------------------

def test_the_settings_body_repeats_nothing_from_its_buttons():
	"""
	Every value lives on its own button. Repeating each setting in a block of
	text above them meant reading the same thing twice and left the buttons
	unable to say what they were set to.
	"""
	store.set("bot.notification_channel", "")
	text, markup = dcb.build_settings()
	labels = harness.keyboard_labels(markup)

	assert store.settings_path() not in text
	assert any("Idioma" in label and "Español" in label for label in labels), labels
	assert any("sin configurar" in label for label in labels), labels

	for label in labels:
		name = label.split(" - ", 1)[-1].split(" · ", 1)[0].strip()
		if name and name not in ("Cerrar", "Volver"):
			assert name not in text, f"'{name}' está en el texto y en un botón a la vez"

	# One row per setting: a label carrying its value cannot share a line
	# without Telegram truncating it. Only the navigation row pairs up, and it
	# carries no value to truncate.
	assert all(len(row) == 1 for row in markup.keyboard[:-1])
	assert len(markup.keyboard[-1]) == 2


def test_the_settings_body_is_only_the_title_unless_something_is_wrong():
	original = store.is_persistent
	try:
		store.is_persistent = lambda: True
		text, _ = dcb.build_settings()
		assert len(text.strip().split("\n")) == 1, repr(text)
		store.is_persistent = lambda: False
		text, _ = dcb.build_settings()
		assert "⚠️" in text, "el aviso de persistencia sí debe aparecer"
	finally:
		store.is_persistent = original


def test_the_update_settings_live_on_their_own_screen():
	"""
	"Include stopped containers" cannot explain itself in a label: it needs both
	"in the update check" and "which containers". A screen of its own says it
	once, at the top.
	"""
	callbacks = harness.keyboard_callbacks(dcb.build_settings()[1])
	assert "settingsUpdates" in callbacks
	for hidden in ("settingsToggle|check_updates", "settingsAskInterval",
					"settingsToggle|check_update_stopped_containers"):
		assert hidden not in callbacks, hidden

	was = store.get("bot.check_updates")
	try:
		for checking in (True, False):
			store.set("bot.check_updates", checking)
			text, _markup = dcb.build_settings_updates()
			assert dcb.get_text("settings_updates_help") in text, "la pantalla necesita su frase explicativa"
			callbacks = harness.keyboard_callbacks(_when())
			assert callbacks[0] == "settingsToggle|check_updates" and callbacks[-4:] == [
				"settingsToggle|check_update_stopped_containers", "settingsContainers", "settings", "cerrar"], callbacks
			# When to check means nothing with the checks turned off.
			assert ("settingsAskInterval" in callbacks) is checking and (dcb.get_text("settings_when_title") in text) is checking
	finally:
		store.set("bot.check_updates", was)


def test_the_updates_row_summarises_its_state():
	store.set("bot.check_updates", True)
	store.set("bot.check_update_every_hours", 6)
	row = [button.text for row in dcb.build_settings()[1].keyboard for button in row
			if button.callback_data == "settingsUpdates"][0]
	assert "6" in row, row

	store.set("bot.check_updates", False)
	row = [button.text for row in dcb.build_settings()[1].keyboard for button in row
			if button.callback_data == "settingsUpdates"][0]
	assert "desactivadas" in row, row

	store.set("bot.check_updates", True)
	store.set("bot.check_update_every_hours", 4)


def test_every_toggle_knows_which_screen_it_is_on():
	"""Otherwise pressing one bounces the user out of where they were working."""
	assert set(dcb.SETTINGS_TOGGLES) == set(dcb.SETTINGS_TOGGLE_SCREEN)
	assert dcb.SETTINGS_TOGGLE_SCREEN["check_update_stopped_containers"] == "updates"
	assert dcb.SETTINGS_TOGGLE_SCREEN["extended_messages"] == "main"


def test_the_clear_channel_button_only_appears_with_a_channel():
	store.set("bot.notification_channel", "")
	assert "settingsClearChannel" not in harness.keyboard_callbacks(dcb.build_settings()[1])
	store.set("bot.notification_channel", "-100123")
	assert "settingsClearChannel" in harness.keyboard_callbacks(dcb.build_settings()[1])
	store.set("bot.notification_channel", "")


def test_the_interval_is_validated():
	assert dcb.apply_settings_text_value("check_update_every_hours", "0.5")[1]
	assert store.get("bot.check_update_every_hours") == 0.5
	assert dcb.apply_settings_text_value("check_update_every_hours", "2,5")[1]
	assert store.get("bot.check_update_every_hours") == 2.5, "debe aceptar coma decimal"

	original = dcb.send_message
	dcb.send_message = lambda *args, **kwargs: None
	try:
		for bad in ("0", "-3", "hola", "", "nan", "inf", "-inf", "1e400", "NaN"):
			assert not dcb.apply_settings_text_value("check_update_every_hours", bad)[1], bad
		assert store.get("bot.check_update_every_hours") == 2.5, "un valor inválido no se guarda"
	finally:
		dcb.send_message = original
	store.set("bot.check_update_every_hours", 4)


def test_an_interval_that_is_not_a_number_falls_back_everywhere():
	"""
	"nan" passed the old "> 0" check, since nan <= 0 is False. Stored, it made
	the menus and the start-up message raise on int() —so the bot crashed on
	every start— and left the wait for the next check never ending.
	"""
	try:
		for stored in (float("nan"), float("inf"), "basura", None, -2):
			store.set("bot.check_update_every_hours", stored)
			assert dcb.update_interval_hours() == 4.0, stored
			assert dcb._format_interval(store.get("bot.check_update_every_hours")) == "4", stored
			dcb.build_settings()
			dcb.build_settings_updates()
			dcb.build_starting_message()
	finally:
		store.set("bot.check_update_every_hours", 4)


def _use_interval():
	"""Back to checking every 4 h, with no time kept: what the other tests expect."""
	store.set("bot.check_update_mode", "interval")
	store.set("bot.check_update_times", [])
	store.set("bot.check_update_every_hours", 4)


def test_an_update_time_is_a_time_of_day_or_a_cron():
	assert dcb.parse_update_time("4") == "0 4 * * *"
	assert dcb.parse_update_time("04:30") == "30 4 * * *"
	assert dcb.parse_update_time(" 0  4 * * 1-5 ") == "0 4 * * 1-5", "los espacios de más no cuentan"
	assert dcb.parse_update_time("@daily") == "@daily"
	for bad in ("24:00", "4:60", "4:5", "", "hola", "@reboot", "0 0 30 2 *", "0 4 * * * *",
				"0 0,1,2,3,4,5,6,7,8,9,10,11,12 * * *"):
		try:
			dcb.parse_update_time(bad)
		except ValueError:
			continue
		raise AssertionError(f"{bad!r} no debería aceptarse")

	assert dcb.describe_update_time("30 4 * * *") == "04:30"
	assert dcb.describe_update_time("0 4 * * 1-5") == "0 4 * * 1-5"
	assert dcb.describe_update_time("0 4,16 * * *") == "0 4,16 * * *"


def _when():
	"""Every button of the settings of the updates, wherever it is in them."""
	return dcb.buttons.plain_markup(*dcb.build_settings_updates())


def test_fixed_times_and_the_interval_are_one_choice():
	"""
	Both at once would check every few hours and at the times as well, and the
	times would mean nothing. Choosing one is leaving the other.
	"""
	sent = []
	original = (dcb.send_message, dcb.render_settings)
	dcb.send_message = lambda *args, **kwargs: sent.append(kwargs.get("message"))
	dcb.render_settings = lambda *args, **kwargs: None
	try:
		store.set("bot.check_updates", True)
		assert dcb.update_check_times() == []
		assert dcb.apply_settings_text_value("check_update_time", "04:00")[1]
		assert dcb.apply_settings_text_value("check_update_time", "16:30")[1]
		assert dcb.update_check_times() == ["0 4 * * *", "30 16 * * *"]
		assert "04:00, 16:30" in dcb.build_starting_message()

		row = next(button.text for row in dcb.build_settings()[1].keyboard for button in row if button.callback_data == "settingsUpdates")
		assert "04:00, 16:30" in row and "cada" not in row, row
		text, _markup = dcb.build_settings_updates()
		assert _unfolded(text) == [dcb.get_text("button_settings_update_at_times")], text
		assert "04:00 · 16:30" in text and "Próxima comprobación" in text
		# A time that is not on the hour has no button of the 24 to take it
		# away with, so it gets one of its own, where the hours are.
		callbacks = harness.keyboard_callbacks(_when())
		assert "settingsUpdateTimeRemove|30 16 * * *" in callbacks
		assert "settingsUpdateTimeRemove|0 4 * * *" not in callbacks, "las 04:00 se quitan con su botón"
		assert all(len(data.encode()) <= 64 for data in callbacks)

		# The same time twice is said, not stored twice.
		assert not dcb.apply_settings_text_value("check_update_time", "4")[1]
		assert store.get("bot.check_update_times") == ["0 4 * * *", "30 16 * * *"]

		# Answering the interval is choosing it: the times stop applying, but
		# are kept for when fixed times are chosen again.
		assert dcb.apply_settings_text_value("check_update_every_hours", "6")[1]
		assert dcb.update_check_times() == []
		assert _unfolded(dcb.build_settings_updates()[0]) == [dcb.get_text("button_settings_update_every", "6")]
		dcb.choose_update_times(1, 1)
		assert dcb.update_check_times() == ["0 4 * * *", "30 16 * * *"]

		# Without the last time there is nothing to go by: back to the interval.
		dcb.remove_update_time(1, 1, "0 4 * * *")
		assert dcb.update_check_times() == ["30 16 * * *"]
		dcb.remove_update_time(1, 1, "30 16 * * *")
		assert store.get("bot.check_update_mode") == "interval"
		assert dcb.update_check_times() == []
	finally:
		dcb.send_message, dcb.render_settings = original
		_use_interval()


def test_choosing_fixed_times_with_none_shows_the_hours():
	shown = []
	original = dcb.render_settings
	dcb.render_settings = lambda chat_id, message_id, screen="main", opens=True: shown.append(screen)
	try:
		_use_interval()
		dcb.choose_update_times(1, 1)
		assert shown == ["updates:times"]
		assert store.get("bot.check_update_mode") == "interval", "sin horas no se puede elegir horas fijas"
	finally:
		dcb.render_settings = original


def test_an_hour_is_picked_with_one_tap_and_taken_away_with_another():
	original = dcb.render_settings
	dcb.render_settings = lambda *args, **kwargs: None
	try:
		_use_interval()
		callbacks = harness.keyboard_callbacks(_when())
		assert [f"settingsUpdateTimeToggle|{hour}" for hour in range(24)] == [data for data in callbacks if "TimeToggle" in data]
		assert "settingsUpdateTimeType" in callbacks, "las horas con minutos y los cron se escriben"

		dcb.toggle_update_hour("c", 1, 1, "4")
		dcb.toggle_update_hour("c", 1, 1, "16")
		assert dcb.update_check_times() == ["0 4 * * *", "0 16 * * *"]
		styles = harness.keyboard_styles(_when())
		assert styles["04:00"] == "success" and styles["05:00"] is None, styles

		for bad in ("24", "-1", "hola", None):
			dcb.toggle_update_hour("c", 1, 1, bad)
		assert dcb.update_check_times() == ["0 4 * * *", "0 16 * * *"], "una hora que no existe no se guarda"

		dcb.toggle_update_hour("c", 1, 1, "4")
		dcb.toggle_update_hour("c", 1, 1, "16")
		assert store.get("bot.check_update_mode") == "interval", "sin horas se vuelve al intervalo"
	finally:
		dcb.render_settings = original
		_use_interval()


def test_hand_edited_update_times_fall_back_to_the_interval():
	"""A mode of "times" with nothing usable in it must not leave the bot never checking."""
	try:
		for stored in ([], ["hola"], ["@reboot"], "0 4 * * *", None):
			store.set("bot.check_update_mode", "times")
			store.set("bot.check_update_times", stored)
			assert dcb.update_check_times() == [], stored
			dcb.build_settings()
			dcb.build_settings_updates()
			dcb.build_starting_message()
	finally:
		_use_interval()


def test_update_times_are_kept_in_the_order_of_the_clock():
	"""Times of day first, by the clock, and the crons after them as they were added."""
	undo = _quiet_bot()
	try:
		_use_interval()
		for typed in ("0 4 * * 1-5", "16:30", "@daily", "4"):
			assert dcb.apply_settings_text_value("check_update_time", typed)[1], typed
		assert dcb.update_check_times() == ["0 4 * * *", "30 16 * * *", "0 4 * * 1-5", "@daily"]
	finally:
		undo(); _use_interval()


def test_a_cron_that_is_a_time_of_day_is_the_same_time_as_its_button():
	"""`00 04 * * *` typed by hand was a second 04:00 that the 04:00 button did not mark."""
	undo = _quiet_bot()
	try:
		_use_interval()
		assert dcb.parse_update_time("00  04 * * *") == "0 4 * * *"
		assert dcb.apply_settings_text_value("check_update_time", "00 04 * * *")[1]
		assert dcb.update_check_times() == ["0 4 * * *"]
		assert not dcb.apply_settings_text_value("check_update_time", "04:00")[1], "ya estaba"
		styles = harness.keyboard_styles(_when())
		assert styles["04:00"] == "success", styles

		# A file edited by hand is read the same way, with no time twice.
		_use_times(["00 04 * * *", "0 4 * * *", "30 2 * * *"])
		assert dcb.update_check_times() == ["30 2 * * *", "0 4 * * *"]
	finally:
		undo(); _use_interval()


def test_there_is_room_for_only_so_many_update_times():
	"""Each is a button, and a line of twenty hours is no line: past the limit an alert says so."""
	alerts = []
	undo = _quiet_bot()
	original = (dcb.answer_callback_quietly, dcb.render_settings)
	dcb.answer_callback_quietly = lambda call_id, text=None, show_alert=False: alerts.append((text, show_alert))
	dcb.render_settings = lambda *a, **k: None
	try:
		_use_interval()
		for hour in range(dcb.MAX_UPDATE_TIMES):
			dcb.toggle_update_hour("c", 1, 1, str(hour))
		assert len(dcb.update_check_times()) == dcb.MAX_UPDATE_TIMES
		assert all(text is None for text, _ in alerts), alerts

		dcb.toggle_update_hour("c", 1, 1, "23")
		assert len(dcb.update_check_times()) == dcb.MAX_UPDATE_TIMES
		assert alerts[-1][1] and str(dcb.MAX_UPDATE_TIMES) in alerts[-1][0], alerts[-1]
		assert not dcb.apply_settings_text_value("check_update_time", "23:30")[1]
		assert len(dcb.update_check_times()) == dcb.MAX_UPDATE_TIMES

		# Taking one away still works, and makes room.
		dcb.toggle_update_hour("c", 1, 1, "0")
		dcb.toggle_update_hour("c", 1, 1, "23")
		assert dcb.update_check_times()[-1] == "0 23 * * *"

		# More than fit, in a file edited by hand, are not all used.
		_use_times([f"{minute} 5 * * *" for minute in range(40)])
		assert len(dcb.update_check_times()) == dcb.MAX_UPDATE_TIMES
		assert sum(map(len, _when().keyboard)) < 100, "más no caben donde no hay mensajes enriquecidos"
	finally:
		dcb.answer_callback_quietly, dcb.render_settings = original
		undo(); _use_interval()


def test_many_update_times_are_summed_up_where_they_share_a_line():
	"""The row of /settings and the starting message name the first few and count the rest."""
	try:
		_use_times(["0 4 * * *", "0 16 * * *"])
		assert dcb.describe_update_times(dcb.update_check_times()) == "04:00, 16:00"
		_use_times([f"0 {hour} * * *" for hour in range(8)])
		assert dcb.describe_update_times(dcb.update_check_times()) == "00:00, 01:00, 02:00 +5"
		row = [button.text for line in dcb.build_settings()[1].keyboard for button in line if "+5" in button.text]
		assert len(row) == 1 and "07:00" not in row[0], row
		assert "+5" in dcb.build_starting_message()
		# Its own screen names every one of them.
		assert "00:00 · 01:00 · 02:00 · 03:00 · 04:00 · 05:00 · 06:00 · 07:00" in dcb.build_settings_updates()[0]
	finally:
		_use_interval()


def test_an_old_button_does_not_cost_the_times_kept_under_the_interval():
	"""
	The buttons of an old message, pressed once the interval was chosen, worked
	on the times in force, which were none: removing one or adding an hour left
	only that, and the rest of the times kept were gone.
	"""
	undo = _quiet_bot()
	original = (dcb.answer_callback_quietly, dcb.render_settings)
	dcb.answer_callback_quietly = lambda *a, **k: None
	dcb.render_settings = lambda *a, **k: None
	try:
		_use_times(["0 4 * * *", "0 16 * * *", "0 20 * * *"])
		store.set("bot.check_update_mode", "interval")

		dcb.remove_update_time(1, 1, "0 16 * * *")
		assert store.get("bot.check_update_times") == ["0 4 * * *", "0 20 * * *"]
		assert store.get("bot.check_update_mode") == "interval", "quitar una no elige las horas fijas"

		dcb.toggle_update_hour("c", 1, 1, "6")
		assert dcb.update_check_times() == ["0 4 * * *", "0 6 * * *", "0 20 * * *"], "añadir sí, y con las guardadas"

		store.set("bot.check_update_mode", "interval")
		assert dcb.apply_settings_text_value("check_update_time", "22:15")[1]
		assert dcb.update_check_times() == ["0 4 * * *", "0 6 * * *", "0 20 * * *", "15 22 * * *"]
	finally:
		dcb.answer_callback_quietly, dcb.render_settings = original
		undo(); _use_interval()


def test_a_time_that_came_round_during_the_pass_is_not_skipped():
	"""
	Counted from when the wait began, a time that came round while the pass
	before it was still running was skipped until its next day. From when that
	pass began, it is due as soon as the pass ends.
	"""
	original = dcb.UPDATE_CHECK_POLL_SECONDS
	dcb.UPDATE_CHECK_POLL_SECONDS = 0.02
	try:
		store.set("bot.check_updates", True)
		_use_times(["* * * * *"])
		started = time.time()
		dcb.wait_for_next_update_check(dcb.datetime.now() - dcb.timedelta(minutes=2))
		assert time.time() - started < 1, "la hora ya había llegado durante la pasada"
	finally:
		dcb.UPDATE_CHECK_POLL_SECONDS = original
		_use_interval()


def test_the_wait_is_told_when_the_pass_began():
	class Waited(Exception):
		pass

	told = []
	original = (dcb.DockerUpdateMonitor._check_fleet, dcb.wait_for_next_update_check)
	was_checking, was_done = store.get("bot.check_updates"), store.state_get("update_check_done")

	def wait(since=None):
		told.append(since)
		raise Waited()

	def slow_pass(self, cold_cache):
		time.sleep(0.2)

	dcb.DockerUpdateMonitor._check_fleet = slow_pass
	dcb.wait_for_next_update_check = wait
	try:
		store.set("bot.check_updates", True)
		_use_interval()
		before = dcb.datetime.now()
		try:
			dcb.DockerUpdateMonitor().detectar_actualizaciones()
		except Waited:
			pass
		after = dcb.datetime.now()
		assert len(told) == 1 and before <= told[0] <= after - dcb.timedelta(seconds=0.15), told
	finally:
		dcb.DockerUpdateMonitor._check_fleet, dcb.wait_for_next_update_check = original
		store.set("bot.check_updates", was_checking)
		store.state_set("update_check_done", was_done)
		_use_interval()


def test_at_fixed_times_switching_the_checks_back_on_waits_for_the_time():
	"""
	Checks switched off and on again at noon, with 04:00 chosen, checked and
	updated there and then. At fixed times they wait for their time, as on
	start; every so many hours they still check at once.
	"""

	class Stop(Exception):
		pass

	def run(times):
		"""What the loop does once the checks are switched back on: "wait" or "pass"."""
		did = []
		sleeps = []

		def sleep(seconds):
			# The loop is asleep with the checks off: this is /settings
			# switching them back on.
			sleeps.append(seconds)
			store.set("bot.check_updates", True)

		def wait(since=None):
			did.append("wait")
			raise Stop()

		def a_pass(self, cold_cache):
			did.append("pass")
			raise Stop()

		original = (dcb.DockerUpdateMonitor._check_fleet, dcb.wait_for_next_update_check, dcb.time.sleep, dcb.error)
		dcb.DockerUpdateMonitor._check_fleet = a_pass
		dcb.wait_for_next_update_check = wait
		dcb.time.sleep = sleep
		try:
			store.set("bot.check_updates", False)
			_use_times(times) if times else _use_interval()
			try:
				dcb.DockerUpdateMonitor().detectar_actualizaciones()
			except Stop:
				pass
		finally:
			dcb.DockerUpdateMonitor._check_fleet, dcb.wait_for_next_update_check, dcb.time.sleep, dcb.error = original
		assert sleeps, "con las comprobaciones apagadas el bucle duerme"
		return did

	was_checking, was_done = store.get("bot.check_updates"), store.state_get("update_check_done")
	try:
		store.state_set("update_check_done", True)
		assert run(["0 4 * * *"]) == ["wait"], "a horas fijas, al reactivar se espera a la hora"
		assert run([])[0] == "pass", "cada X horas, al reactivar se comprueba ya"
	finally:
		store.set("bot.check_updates", was_checking)
		store.state_set("update_check_done", was_done)
		_use_interval()


def test_only_the_choice_in_force_has_something_marked():
	"""With both marked, the other read as something that also applied."""
	marked = lambda: [label for label, style in harness.keyboard_styles(_when()).items() if style == "success" and re.search(r"\d", label)]
	try:
		_use_interval()
		assert marked() == ["4 h"], marked()
		_use_times(["0 4 * * *"])
		assert marked() == ["04:00"], marked()
	finally:
		_use_interval()


def test_when_to_check_is_chosen_without_leaving_the_screen():
	"""Three screens, one inside another, to end up tapping "12 h"."""
	undo = _quiet_bot()
	shown = []
	original = dcb.render_settings
	dcb.render_settings = lambda chat_id, message_id, screen="main", opens=True: shown.append(screen)
	every = lambda: dcb.get_text("button_settings_update_every", "4")
	times = dcb.get_text("button_settings_update_at_times")
	try:
		_use_interval()
		assert _unfolded(dcb.build_settings_updates()[0]) == [every()]
		# Looking for a time to pick, the hours are unfolded too.
		assert _unfolded(dcb.build_settings_screen("updates:times")[0]) == [every(), times]
		_use_times(["0 4 * * *", "40 4 * * *", "0 4 * * 1-5"])
		text, _markup = dcb.build_settings_updates()
		assert _unfolded(text) == [times] and "04:00 · 04:40 · 0 4 * * 1-5" in text

		# The hours stay unfolded when the last one is taken away.
		for cron in ("40 4 * * *", "0 4 * * 1-5", "0 4 * * *"):
			dcb.remove_update_time(1, 1, cron)
		dcb.toggle_update_hour("c", 1, 1, "4")
		dcb.toggle_update_hour("c", 1, 1, "4")
		assert shown == ["updates:times"] * 5 and dcb.update_check_times() == [], shown
	finally:
		dcb.render_settings = original
		undo(); _use_interval()


def test_going_back_to_the_other_choice_keeps_what_it_had():
	"""An interval typed by hand, or the times of before, had to be put in again."""
	undo = _quiet_bot()
	original = dcb.render_settings
	dcb.render_settings = lambda *a, **k: None
	labelled = lambda: {button.callback_data: button.text for row in _when().keyboard for button in row}
	try:
		store.set("bot.check_update_every_hours", 0.5)
		_use_times(["0 4 * * *", "0 16 * * *"])
		assert labelled()["settingsUpdateEvery"] == "0.5 h" and "settingsUpdateAtTimes" not in labelled()
		dcb.choose_update_interval(1, 1)
		assert dcb.update_check_times() == [] and dcb.update_interval_hours() == 0.5
		assert harness.keyboard_styles(_when())["0.5 h"] == "success"
		assert labelled()["settingsUpdateAtTimes"] == "↩️ 04:00, 16:00", labelled()
		dcb.choose_update_times(1, 1)
		assert dcb.update_check_times() == ["0 4 * * *", "0 16 * * *"]
	finally:
		dcb.render_settings = original
		undo(); _use_interval()


def test_the_settings_say_when_the_next_check_is():
	was, original = store.get("bot.check_updates"), dcb._interval_since
	store.set("bot.check_updates", True)
	said = lambda: dcb.get_text("settings_when_next", "").strip() in dcb.build_settings_updates()[0]
	try:
		_use_interval()
		dcb._interval_since = None
		assert not said(), "aún no se sabe"
		dcb._interval_since = dcb.datetime.now() - dcb.timedelta(hours=1)
		due = dcb._interval_since + dcb.timedelta(hours=4)
		assert dcb.get_text("settings_when_next", formatting.day_and_time(due)) in dcb.build_settings_updates()[0]
		dcb._interval_since = dcb.datetime.now() - dcb.timedelta(hours=5)
		assert not said(), "la hora ya pasó: se está comprobando"
	finally:
		dcb._interval_since = original
		store.set("bot.check_updates", was)


def test_the_usual_intervals_are_buttons_and_any_other_is_typed():
	undo = _quiet_bot()
	original = dcb.render_settings
	dcb.render_settings = lambda *a, **k: None
	try:
		_use_interval()
		styles = harness.keyboard_styles(_when())
		assert styles["4 h"] == "success" and styles["12 h"] is None, styles
		assert "settingsAskInterval" in harness.keyboard_callbacks(_when())

		# Picking one is choosing the interval, from fixed times too.
		_use_times(["0 4 * * *"])
		dcb.set_update_interval(1, 1, "12")
		assert dcb.update_interval_hours() == 12 and dcb.update_check_times() == []
		assert harness.keyboard_styles(_when())["12 h"] == "success"

		for bad in ("5", "0", "x", ""):
			dcb.set_update_interval(1, 1, bad)
			assert dcb.update_interval_hours() == 12, bad

		# A typed one is one more, and the one marked.
		assert dcb.apply_settings_text_value("check_update_every_hours", "0.5")[1]
		styles = harness.keyboard_styles(_when())
		assert styles["0.5 h"] == "success" and styles["12 h"] is None, styles
	finally:
		dcb.render_settings = original
		undo(); _use_interval()


def test_at_fixed_times_the_interval_does_not_end_the_wait():
	"""
	The time coming round is what ends it, however short the interval kept from
	before: the two do not add up.
	"""
	original = (dcb.UPDATE_CHECK_POLL_SECONDS, dcb.next_update_time)
	dcb.UPDATE_CHECK_POLL_SECONDS = 0.02
	dcb.next_update_time = lambda times, after: after + dcb.timedelta(seconds=0.3)
	try:
		store.set("bot.check_updates", True)
		store.set("bot.check_update_every_hours", 0.00001)
		store.set("bot.check_update_mode", "times")
		store.set("bot.check_update_times", ["0 4 * * *"])
		started = time.time()
		dcb.wait_for_next_update_check()
		assert 0.25 < time.time() - started < 2
	finally:
		dcb.UPDATE_CHECK_POLL_SECONDS, dcb.next_update_time = original
		_use_interval()


def _use_times(times):
	"""Fixed times in force, as choosing them from /settings leaves them."""
	store.set("bot.check_update_times", times)
	store.set("bot.check_update_mode", "times")


def _wait_in_background():
	"""Starts a wait for the next check, and returns what says it ended and when."""
	ended = []
	thread = threading.Thread(
		target=lambda: (dcb.wait_for_next_update_check(), ended.append(time.time())), daemon=True)
	thread.start()
	return thread, ended


def test_times_set_during_a_wait_count_from_when_they_were_set():
	"""
	Counted from when the wait began, a time added at 10:00 that had gone by at
	08:00 started a check at once: on its own, an update in mid-morning.
	"""
	original = (dcb.UPDATE_CHECK_POLL_SECONDS, dcb.next_update_time)
	dcb.UPDATE_CHECK_POLL_SECONDS = 0.02
	# The next time is always 0.3 s after the moment it is counted from.
	dcb.next_update_time = lambda times, after: after + dcb.timedelta(seconds=0.3)
	try:
		store.set("bot.check_updates", True)
		store.set("bot.check_update_every_hours", 10)
		thread, ended = _wait_in_background()
		time.sleep(0.5)
		assert not ended
		changed = time.time()
		_use_times(["0 8 * * *"])
		thread.join(3)
		assert ended and ended[0] - changed >= 0.25, "elegir una hora no debe comprobar en el acto"
	finally:
		dcb.UPDATE_CHECK_POLL_SECONDS, dcb.next_update_time = original
		_use_interval()


def test_the_interval_chosen_during_a_wait_at_fixed_times_starts_then():
	"""Hours spent waiting for a fixed time are not the interval's to count."""
	original = (dcb.UPDATE_CHECK_POLL_SECONDS, dcb.next_update_time)
	dcb.UPDATE_CHECK_POLL_SECONDS = 0.02
	dcb.next_update_time = lambda times, after: after + dcb.timedelta(hours=1)
	try:
		store.set("bot.check_updates", True)
		store.set("bot.check_update_every_hours", 0.0001)  # 0.36 s
		_use_times(["0 8 * * *"])
		thread, ended = _wait_in_background()
		time.sleep(0.5)
		assert not ended
		changed = time.time()
		store.set("bot.check_update_mode", "interval")
		thread.join(3)
		assert ended and ended[0] - changed >= 0.3, "pasar al intervalo no debe comprobar en el acto"
	finally:
		dcb.UPDATE_CHECK_POLL_SECONDS, dcb.next_update_time = original
		_use_interval()


def test_at_fixed_times_the_bot_does_not_check_on_start():
	"""
	Checking on every start would update at whatever hour the bot was restarted.
	A fresh install still checks at once, since that pass only fills the cache.
	"""

	class Waited(Exception):
		pass

	passes = []
	original = (dcb.DockerUpdateMonitor._check_fleet, dcb.wait_for_next_update_check)
	was_done = store.state_get("update_check_done")

	def wait(since=None):
		raise Waited()

	def run():
		try:
			dcb.DockerUpdateMonitor().detectar_actualizaciones()
		except Waited:
			pass

	dcb.DockerUpdateMonitor._check_fleet = lambda self, cold_cache: passes.append(cold_cache)
	dcb.wait_for_next_update_check = wait
	try:
		store.set("bot.check_updates", True)
		store.set("bot.check_update_mode", "times")
		store.set("bot.check_update_times", ["0 4 * * *"])
		store.state_set("update_check_done", True)
		run()
		assert passes == [], "a horas fijas no se comprueba al arrancar"

		store.state_set("update_check_done", False)
		run()
		assert passes == [True], "una instalación nueva llena la caché al arrancar"
	finally:
		dcb.DockerUpdateMonitor._check_fleet, dcb.wait_for_next_update_check = original
		store.state_set("update_check_done", was_done)
		_use_interval()


def test_the_channel_is_verified_before_being_saved():
	"""
	Saving an id the bot cannot post to would send every notification into the
	void, with nothing in the interface to explain why. Being able to see the
	chat was not enough: a public channel can be seen by anyone, and an admin
	of it without the right to post can see it too. So a message is posted.
	"""
	store.set("bot.notification_channel", "")
	original_send, original_post = dcb.send_message, dcb.bot.send_message
	dcb.send_message = lambda *args, **kwargs: None
	posted = []
	try:
		dcb.bot.send_message = lambda *args, **kwargs: (_ for _ in ()).throw(Exception("not enough rights"))
		assert not dcb.apply_settings_text_value("notification_channel", "-100999")[1]
		assert store.get("bot.notification_channel") == ""

		dcb.bot.send_message = lambda chat_id, text, **kwargs: posted.append((chat_id, text)) or MagicMock()
		assert dcb.apply_settings_text_value("notification_channel", "-100999")[1]
		assert store.get("bot.notification_channel") == "-100999"
		assert posted == [("-100999", dcb.get_text("settings_channel_test"))], posted
	finally:
		dcb.send_message, dcb.bot.send_message = original_send, original_post
	store.set("bot.notification_channel", "")


def test_an_unknown_setting_writes_nothing():
	assert not dcb.apply_settings_text_value("does_not_exist", "x")[1]


# ---------------------------------------------------------------------------
# The language picker
# ---------------------------------------------------------------------------

def test_the_language_picker_marks_the_current_one():
	store.set("bot.language", "ES")
	styles = harness.keyboard_styles(dcb.build_language_keyboard())
	assert styles["Español"] == "success" and styles["English"] is None, styles
	assert "settings" in harness.keyboard_callbacks(dcb.build_language_keyboard())


def test_the_first_run_picker_marks_nothing():
	"""
	There is no previous choice to go back to, and the default is a fallback the
	user never picked, so marking it would be a lie.
	"""
	keyboard = dcb.build_language_keyboard(with_back=False, mark_current=False)
	labels = harness.keyboard_labels(keyboard)
	assert "Español" in labels and not any(harness.keyboard_styles(keyboard).values())
	assert len(labels) == len(dcb.SUPPORTED_LANGUAGES)
	assert "settings" not in harness.keyboard_callbacks(keyboard)


def test_every_language_has_a_name_of_its_own():
	assert set(dcb.SUPPORTED_LANGUAGES) == set(dcb.LANGUAGE_NAMES)


def test_answering_the_mute_prompt_goes_through_the_registry():
	"""
	The core used to call cmd_mute directly. Once the commands moved out that
	was a NameError waiting for someone to answer the prompt, and no test
	reached it: the static check did.
	"""
	assert "/mute" in dcb.COMMAND_ACTIONS
	source = io.open(os.path.join(harness.SRC, "core.py"), encoding="utf-8").read()
	assert "cmd_mute(" not in source, "el núcleo no debe llamar a un comando por su nombre"


def test_mute_asks_for_its_argument_when_pressed_as_a_button():
	asked = {}
	original = dcb.ask_text_input
	dcb.ask_text_input = lambda user, field, prompt, back_to="main", **kw: asked.update(
		field=field, back=back_to)
	try:
		commands.cmd_mute(user_id=1)
	finally:
		dcb.ask_text_input = original
	assert asked == {"field": "mute_minutes", "back": None}, asked


# ---------------------------------------------------------------------------
# The main menu
# ---------------------------------------------------------------------------

def _registered_commands():
	"""The command names the Telegram handler is subscribed to."""
	path = os.path.join(harness.SRC, "core.py")
	line = [l for l in io.open(path, encoding="utf-8")
			if l.startswith("@bot.message_handler(commands=")][0]
	return set(re.findall(r'"([a-z]+)"', line))


def test_no_command_was_lost():
	"""Both directions, so an orphan cannot slip in either way."""
	registered = _registered_commands()
	for name in registered - {"start"}:
		assert f"/{name}" in dcb.COMMAND_ACTIONS, f"/{name} se acepta pero no tiene acción"
	for command in dcb.COMMAND_ACTIONS:
		assert command.lstrip("/") in registered, f"{command} tiene acción pero no se acepta"


def test_every_command_is_in_the_menu_once_folded_by_category():
	"""Each category was a screen of its own, one more trip to the bot to show what was known already."""
	text, markup = dcb.build_start_menu()
	pressed = [data.split("|")[1] for data in harness.keyboard_callbacks(dcb.buttons.plain_markup(text, markup)) if data.startswith("startCommand|")]
	# The ones stopped, in the text, are a name and not one of its rows.
	assert len(pressed) == len(set(pressed)), pressed
	assert set(pressed) == {command.lstrip("/") for command in dcb.COMMAND_ACTIONS}, pressed
	assert text.count("<details") == len(dcb.START_CATEGORY_COMMANDS)
	assert _unfolded(text) == [dcb.get_text("start_cat_containers")] and _nav(markup) == ["startCommand|settings", "cerrar"]
	for category in dcb.START_CATEGORY_COMMANDS:
		assert _unfolded(dcb.build_start_menu(category)[0]) == [dcb.get_text(f"start_cat_{category}")]


def _locale_names():
	return sorted(
		name[:-len(".json")]
		for name in os.listdir(os.path.join(os.path.dirname(dcb.__file__), "locale"))
		if name.endswith(".json")
	)


def _all_locale_strings():
	"""Every (locale, key, text) triple, for the checks that sweep the lot."""
	for locale in _locale_names():
		for key, value in i18n.load_locale(locale).items():
			if isinstance(value, str):
				yield locale, key, value


def test_every_locale_has_every_key():
	"""
	A key missing from a locale falls back to English mid-message, so half the
	interface changes language without warning. Nothing catches that at runtime.
	"""
	base = i18n.load_locale("en")
	for locale in _locale_names():
		keys = i18n.load_locale(locale)
		missing = sorted(set(base) - set(keys))
		assert not missing, f"{locale}: faltan {len(missing)} claves: {missing[:10]}"


def test_no_locale_carries_keys_nobody_reads():
	"""Left over from a text that was removed: dead weight nobody notices."""
	base = i18n.load_locale("en")
	for locale in _locale_names():
		extra = sorted(set(i18n.load_locale(locale)) - set(base))
		assert not extra, f"{locale}: sobran {extra}"


# Locale keys the code builds instead of naming: `get_text(f"start_cmd_{key}")`
# and friends. A prefix here exempts every key under it, so the list stays as
# short as the code allows.
DYNAMIC_TEXT_PREFIXES = (
	"start_cat_", "start_cmd_", "schedule_prune_", "schedule_action_",
	"schedule_label_", "schedule_edit_", "confirm_prune_", "weekday_",
)


def test_every_locale_key_is_read_by_something():
	"""
	Twenty-seven keys were being translated into eight languages and rendered
	nowhere — 216 strings. Some were leftovers of features that got
	restructured (the multi-select flow only ever existed for updates, so its
	run/stop/restart texts had nothing to reach them); the cron shortcut help
	was a duplicate of what `schedule_ask_cron` already says; and five whole
	`schedule_action_*` descriptions were real text for a screen that showed
	its buttons in English instead.

	Nothing caught it: the locale checks compared the files against each other,
	so a key present in all eight and read by none looked perfectly consistent.
	"""
	import glob

	code = "".join(io.open(path, encoding="utf-8").read()
					for path in glob.glob(os.path.join(os.path.dirname(dcb.__file__), "*.py")))
	keys = set(i18n.load_locale("es"))

	# Named outright, or handed over as a value — the menu tables keep their
	# text in dicts (`'message_key': 'starting'`) and pass it on later.
	used = set(re.findall(r"""get_text\(\s*['"]([A-Za-z_0-9]+)['"]""", code))
	used |= set(re.findall(r"""['"]([A-Za-z_0-9]+)['"]""", code)) & keys

	dead = sorted(k for k in keys - used
					if not k.startswith(DYNAMIC_TEXT_PREFIXES))
	assert not dead, (
		f"{len(dead)} claves de idioma que nada renderiza "
		f"({len(dead) * len(_locale_names())} cadenas traducidas):\n"
		+ "\n".join(f"  {k}" for k in dead))


def test_a_translation_keeps_the_placeholders_of_the_original():
	"""
	get_text substitutes $1, $2... positionally: a translation that drops one
	silently loses the datum, and one that invents another prints it raw.
	"""
	base = i18n.load_locale("en")
	placeholders = lambda text: sorted(set(re.findall(r"\$[0-9]", text)))
	for locale in _locale_names():
		keys = i18n.load_locale(locale)
		for key, original in base.items():
			assert placeholders(keys[key]) == placeholders(original), (locale, key)


def test_every_menu_label_exists():
	in_menu = {"settings", *(name for commands in dcb.START_CATEGORY_COMMANDS.values() for name in commands)}

	for locale in ("es", "en"):
		keys = i18n.load_locale(locale)
		for key in ("start_title", "start_containers", "mute_ask_minutes"):
			assert key in keys, f"{key} falta en {locale}"
		for category in dcb.START_CATEGORY_COMMANDS:
			assert f"start_cat_{category}" in keys, f"start_cat_{category} falta en {locale}"
		for name in in_menu:
			assert f"start_cmd_{name}" in keys, f"start_cmd_{name} falta en {locale}"


def test_the_menu_survives_docker_being_unreachable():
	original = dcb.DockerManager.list_containers
	dcb.DockerManager.list_containers = lambda *a, **kw: (_ for _ in ()).throw(Exception("down"))
	try:
		assert dcb._start_summary() == dcb.get_text("starting_no_docker")
		text, _ = dcb.build_start_menu()
		assert "Docker Controller Bot" in text
	finally:
		dcb.DockerManager.list_containers = original


def test_the_local_manager_follows_a_reconnection():
	"""A manager kept from start-up went on using a client that had been closed."""
	_with_hosts([HOST_FIXTURE[0]], unreachable=())
	try:
		before = dcb.local_manager().client
		dcb.disconnect_host("h_local")
		assert dcb.local_manager().client is not before
		assert dcb.port_manager.default_manager().client is dcb.local_manager().client
	finally:
		_restore_hosts()


def test_every_settings_screen_offers_back_and_close():
	"""
	Half a navigation row is worse than none: a screen with only Volver leaves
	the menu stuck open, and one with only Cerrar turns going up a level into
	starting over from /start.
	"""
	screens = {
		"settings": dcb.build_settings()[1],
		"updates": dcb.build_settings_updates()[1],
		"language": dcb.build_language_keyboard(),
		"columns": harness.capture_edit(dcb, dcb.show_settings_columns, 1, 2)[1],
	}
	for name, markup in screens.items():
		row = [button.callback_data for button in markup.keyboard[-1]]
		assert len(row) == 2, (name, row)
		assert row[1] == "cerrar", (name, row)
		assert row[0] != "cerrar", (name, row)


# ---------------------------------------------------------------------------
# Container references and the multi-host listing
# ---------------------------------------------------------------------------

def test_a_reference_carries_its_host():
	"""
	Five hex characters are only unique within one daemon, so what travels in
	a button has to say which machine it means.
	"""
	assert dcb.make_ref("h_5f55", "9a3b1c2d3e4f") == "h_5f55:9a3b1"
	assert dcb.parse_ref("h_5f55:9a3b1") == ("h_5f55", "9a3b1")
	assert dcb.ref_host("h_5f55:9a3b1") == "h_5f55"
	assert dcb.ref_id("h_5f55:9a3b1") == "9a3b1"


def test_a_bare_id_still_means_the_local_host():
	"""
	That is what a button sent before the upgrade carries. Pressing one has to
	keep working rather than failing with something inscrutable.
	"""
	local = dcb.host_registry.local_host_id()
	assert dcb.parse_ref("9a3b1") == (local, "9a3b1")
	assert dcb.ref_host("9a3b1") == local
	assert dcb.parse_ref("") == (local, "")
	assert dcb.parse_ref(None) == (local, "")


def test_a_reference_to_an_unreachable_host_finds_nothing():
	"""Rather than raising, so a stale button gives the usual "not found"."""
	_with_hosts(HOST_FIXTURE)
	try:
		owner, container = dcb.find_container("h_nas:abc12")
		assert (owner, container) == (None, None)
	finally:
		_restore_hosts()


def test_the_single_host_listing_is_unchanged():
	"""
	The golden rule of the release: with one host the bot has to read exactly
	as it did before hosts existed, byte for byte.
	"""
	registry = _with_hosts([HOST_FIXTURE[0]], unreachable=())
	fake = [_container("nginx", "running"), _container("redis", "exited")]
	original = dcb.DockerManager.list_containers
	dcb.DockerManager.list_containers = lambda self, comando="": fake
	try:
		assert registry.is_single_host()
		grouped = dcb.display_all_hosts(comando="/list")
		plain = dcb.display_containers(fake, "h_local")
		assert grouped == plain, "con un host no debe añadirse ninguna cabecera"
		assert "🖥️" not in grouped
	finally:
		dcb.DockerManager.list_containers = original
		_restore_hosts()


def test_several_hosts_get_a_section_each():
	_with_hosts(HOST_FIXTURE, unreachable=())
	fake = {
		"h_local": [_container("nginx", "running")],
		"h_nas": [_container("plex", "running"), _container("tautulli", "exited")],
	}
	original = dcb.DockerManager.list_containers
	dcb.DockerManager.list_containers = lambda self, comando="": fake[self.host_id]
	try:
		out = dcb.display_all_hosts(comando="/list")
		assert "casa" in out and "nas" in out
		assert out.index("casa") < out.index("nas"), "el orden debe ser el de los ajustes"
		assert "nginx" in out and "plex" in out and "tautulli" in out
	finally:
		dcb.DockerManager.list_containers = original
		_restore_hosts()


def test_twelve_hosts_are_listed_in_several_messages():
	"""
	/list sent the whole fleet as one message, and past 4096 characters
	Telegram refuses it: with a dozen hosts the command answered nothing at
	all. Every piece has to fit, keep its lists balanced, and between them
	carry every container; the close button goes on the last one only.
	"""
	hosts = [{"id": "h_local", "alias": "host0", "url": "unix:///var/run/docker.sock", "local": True}]
	hosts += [{"id": f"h_{n:02d}", "alias": f"host{n}", "url": f"tcp://host{n}:2375"} for n in range(1, 12)]
	_with_hosts(hosts, unreachable=())
	original = (dcb.DockerManager.list_containers, dcb.send_message, dcb.delete_message)
	dcb.DockerManager.list_containers = lambda self, comando="": [
		_container(f"{self.host_id}-servicio-{n:02d}", "running" if n % 3 else "exited") for n in range(25)]
	sent, deleted = [], []

	def send(message=None, reply_markup=None, **_):
		sent.append((message, reply_markup))
		return MagicMock(message_id=900 + len(sent), chat=MagicMock(id=9))

	dcb.send_message = send
	dcb.delete_message = lambda message_id, chat_id=None, left=None: deleted.append(message_id)
	try:
		commands.cmd_list()
		assert len(sent) > 1, sent
		for message, _ in sent:
			assert dcb.buttons.length(message) <= dcb.MESSAGE_SPLIT_BUDGET, len(message)
			_assert_telegram_html(message, "trozo de /list")
		assert [markup is not None for _, markup in sent] == [False] * (len(sent) - 1) + [True]
		# Every piece after the first starts with a host's heading: a cut
		# between the counts and the list left the heading on its own.
		for message, _ in sent[1:]:
			assert message.startswith("<h2>🖥️"), message[:80]
		everything = "\n".join(message for message, _ in sent)
		for host in hosts:
			for n in range(25):
				assert f"{host['id']}-servicio-{n:02d}" in everything, (host, n)
		# Closing the last piece takes the earlier ones with it: the close
		# button only deleted the message it was on.
		last = 900 + len(sent)
		dcb.delete_companions(9, last)
		assert deleted == list(range(901, last)), deleted
		dcb.delete_companions(9, last)
		assert deleted == list(range(901, last)), "solo una vez"
	finally:
		dcb.DockerManager.list_containers, dcb.send_message, dcb.delete_message = original
		_restore_hosts()


def test_a_message_that_fits_is_not_split():
	text = "🖥️ <b>casa</b>\n<pre>🐳 🟢 nginx\n</pre>"
	assert dcb.split_for_telegram(text) == [text]


def test_a_split_prefers_a_blank_line_and_reopens_the_pre():
	block = "\n".join(f"  🟢 servicio-{n:03d}" for n in range(30))
	text = f"📊 <b>Contenedores:</b> 90\n\n<pre>{block}\n\n{block}\n\n{block}\n</pre>"
	pieces = dcb.split_for_telegram(text, budget=1000)
	assert len(pieces) == 3, pieces
	for piece in pieces:
		assert len(piece) <= 1000, len(piece)
		assert piece.count("<pre>") == piece.count("</pre>") == 1, piece
	# Cut on the blank lines, so each project stays in one piece.
	assert pieces[1].startswith("<pre>  🟢 servicio-000"), pieces[1]
	assert pieces[1].endswith("servicio-029</pre>"), pieces[1]


def test_a_host_that_is_down_is_reported_not_hidden():
	"""
	Quietly showing fewer containers than the user has is worse than saying a
	machine is unreachable: they would think something had been deleted.

	The real listing path is used here, so the exclusion comes from the client
	failing rather than from a mock deciding it should.
	"""
	_with_hosts(HOST_FIXTURE)  # nas falla en todas sus llamadas
	try:
		sections = dcb.hosts_with_containers()
		assert [entry["id"] for entry, _, _ in sections] == ["h_local"]
		assert [entry["id"] for entry in dcb.unreachable_hosts(sections)] == ["h_nas"]

		out = dcb.display_all_hosts(comando="/list")
		assert "nas" in out
		assert "🔴" in out, out
	finally:
		_restore_hosts()


def test_a_host_that_fails_mid_listing_does_not_break_the_rest():
	"""A daemon can answer a ping and then fail the very next call."""
	_with_hosts(HOST_FIXTURE, unreachable=())
	original = dcb.DockerManager.list_containers

	def flaky(self, comando=""):
		if self.host_id == "h_nas":
			raise Exception("connection reset by peer")
		return [_container("nginx", "running")]

	dcb.DockerManager.list_containers = flaky
	try:
		sections = dcb.hosts_with_containers()
		assert [entry["id"] for entry, _, _ in sections] == ["h_local"]
		out = dcb.display_all_hosts(comando="/list")
		assert "nginx" in out
	finally:
		dcb.DockerManager.list_containers = original
		_restore_hosts()



def test_a_hung_host_does_not_hold_the_listing():
	"""
	A machine that answers a ping and then never answers the listing used to
	hold every menu for its whole timeout, and only then was the next host
	tried. With one host unplugged the bot looked frozen.

	The listings run at once now, under one deadline: what answers in time is
	shown, and what does not counts as down for that sweep.
	"""
	_with_hosts(HOST_FIXTURE, unreachable=())
	gate = threading.Event()
	original = dcb.DockerManager.list_containers

	def hangs(self, comando=""):
		if self.host_id == "h_nas":
			gate.wait(30)
			raise Exception("connection reset by peer")
		return [_container("nginx", "running")]

	dcb.DockerManager.list_containers = hangs
	try:
		started = time.monotonic()
		sections = dcb.hosts_with_containers(list_deadline_seconds=0.3)
		elapsed = time.monotonic() - started
		assert [entry["id"] for entry, _, _ in sections] == ["h_local"], sections
		assert elapsed < 5, f"la máquina colgada retuvo el listado {elapsed:.1f}s"
	finally:
		gate.set()
		dcb.DockerManager.list_containers = original
		_restore_hosts()


def test_a_host_still_listing_is_not_asked_again():
	"""
	A blocking socket read cannot be cancelled, so the thread of a host that
	hangs is left behind. Asking it again on the next menu would leave another
	one behind on every refresh, for a machine that is not answering anyway.
	"""
	_with_hosts(HOST_FIXTURE, unreachable=())
	gate = threading.Event()
	entered = []
	original = dcb.DockerManager.list_containers

	def hangs(self, comando=""):
		if self.host_id == "h_nas":
			entered.append(self.host_id)
			gate.wait(30)
			raise Exception("connection reset by peer")
		return [_container("nginx", "running")]

	dcb.DockerManager.list_containers = hangs
	try:
		first = dcb.hosts_with_containers(list_deadline_seconds=0.3)
		second = dcb.hosts_with_containers(list_deadline_seconds=0.3)
		assert [entry["id"] for entry, _, _ in first] == ["h_local"], first
		assert [entry["id"] for entry, _, _ in second] == ["h_local"], second
		assert entered == ["h_nas"], f"se lanzó un segundo listado sobre un host colgado: {entered}"
	finally:
		gate.set()
		dcb.DockerManager.list_containers = original
		_restore_hosts()


def test_a_host_that_fails_does_not_make_the_others_reconnect():
	"""
	Giving up on a host used to clear the cached manager of every machine, so
	one of them failing made all the rest reconnect. With an ssh host in the
	fleet that is neither instant nor free, and none of them had done anything
	wrong.
	"""
	_with_hosts(HOST_FIXTURE, unreachable=())
	original = dcb.DockerManager.list_containers

	def flaky(self, comando=""):
		if self.host_id == "h_nas":
			raise Exception("connection reset by peer")
		return [_container("nginx", "running")]

	dcb.DockerManager.list_containers = flaky
	try:
		healthy = dcb.manager("h_local")
		dcb.hosts_with_containers()
		assert dcb.manager("h_local") is healthy, "el host sano tuvo que reconectar"
		assert "h_nas" not in dcb._managers, "el host que falló siguió cacheado"
	finally:
		dcb.DockerManager.list_containers = original
		_restore_hosts()


def test_the_update_daemon_checks_the_fleet_and_then_waits():
	"""
	Regression: the pass once sat outside the daemon's `while True`, one indent
	short. What was left inside was the "checks are off" branch and two cheap
	assignments, so with checks on the loop spun at full speed, no host was
	ever checked and no update was ever reported.

	Run in a thread on purpose: with the bug there is nothing to assert on,
	only a loop that never comes back.
	"""

	class Waited(Exception):
		"""Stands in for the wait, so the loop ends after one pass."""

	passes = []
	original = (dcb.DockerUpdateMonitor._check_fleet, dcb.wait_for_next_update_check)
	was_checking = store.get("bot.check_updates")
	# The pass marks the first check done; left so, later tests would inherit it.
	was_done = store.state_get("update_check_done")

	def wait(since=None):
		raise Waited()

	def run():
		try:
			dcb.DockerUpdateMonitor().detectar_actualizaciones()
		except Waited:
			pass

	dcb.DockerUpdateMonitor._check_fleet = lambda self, cold_cache: passes.append(cold_cache)
	dcb.wait_for_next_update_check = wait
	store.set("bot.check_updates", True)
	thread = threading.Thread(target=run, daemon=True)
	try:
		thread.start()
		thread.join(10)
		# Left as it is, a loop with the bug would spin hot for the rest of the
		# run; switching checks off is what puts it to sleep instead.
		store.set("bot.check_updates", False)
		assert not thread.is_alive(), "el bucle nunca llegó a esperar: gira sin comprobar nada"
		assert len(passes) == 1, passes
	finally:
		dcb.DockerUpdateMonitor._check_fleet, dcb.wait_for_next_update_check = original
		store.set("bot.check_updates", was_checking)
		store.state_set("update_check_done", was_done)


def test_a_pass_that_fails_does_not_end_the_update_checks():
	"""
	Only each host was guarded. Anything else that raised —listing the hosts,
	the message, saving its state on a full disk— killed the thread, and the
	bot never checked for updates again until it was restarted.
	"""

	class Waited(Exception):
		pass

	passes = []
	waits = []
	original = (dcb.DockerUpdateMonitor._check_fleet, dcb.wait_for_next_update_check)
	was_checking = store.get("bot.check_updates")
	# The pass marks the first check done; left so, later tests would inherit it.
	was_done = store.state_get("update_check_done")

	def failing_pass(self, cold_cache):
		passes.append(cold_cache)
		raise OSError("No space left on device")

	def wait(since=None):
		waits.append(1)
		if len(waits) >= 2:
			raise Waited()

	dcb.DockerUpdateMonitor._check_fleet = failing_pass
	dcb.wait_for_next_update_check = wait
	store.set("bot.check_updates", True)
	try:
		try:
			dcb.DockerUpdateMonitor().detectar_actualizaciones()
		except Waited:
			pass
		assert len(passes) == 2, f"dejó de comprobar tras {len(passes)} pasada(s)"
	finally:
		dcb.DockerUpdateMonitor._check_fleet, dcb.wait_for_next_update_check = original
		store.set("bot.check_updates", was_checking)
		store.state_set("update_check_done", was_done)


def test_a_failed_pull_keeps_what_was_known_about_the_update():
	"""
	A failed pull —a Docker Hub rate limit, say— forgot the cached state, so
	the next pass that worked took an already announced update for a new one
	and announced it again.
	"""
	_with_hosts([HOST_FIXTURE[0]], unreachable=())
	plex = _container("plex", "running", image="plex:latest")
	plex.image.id = "sha256:old"
	owner = MagicMock()
	# Pulled through the API, so an error inside the stream is seen too.
	owner.client.api.pull.side_effect = Exception("429 Too Many Requests")
	try:
		dcb.save_container_update_status("plex:latest", "plex", True, "h_local")
		found, has_new = dcb.DockerUpdateMonitor()._check_host(HOST_FIXTURE[0], owner, False, [plex])
		assert (found, has_new) == ([], False), (found, has_new)
		assert dcb.read_container_update_status("plex:latest", "plex", "h_local") is True
	finally:
		dcb.save_container_update_status("plex:latest", "plex", None, "h_local")
		_restore_hosts()


def test_one_pull_per_image_and_pass():
	"""Five services on one image were five manifest requests against Docker Hub's rate limit."""
	_with_hosts([HOST_FIXTURE[0]], unreachable=())
	services = []
	for name in ("web", "worker", "beat"):
		service = _container(name, "running", image="app:latest")
		service.image.id = "sha256:same"
		services.append(service)
	owner = MagicMock()
	owner.client.api.pull.return_value = []
	owner.client.images.get.return_value = MagicMock(id="sha256:same")
	try:
		dcb.DockerUpdateMonitor()._check_host(HOST_FIXTURE[0], owner, False, services)
		assert owner.client.api.pull.call_count == 1, owner.client.api.pull.call_args_list
		# A failure is remembered for the rest of the pass too.
		owner.client.api.pull.reset_mock()
		owner.client.api.pull.side_effect = Exception("429 Too Many Requests")
		dcb.DockerUpdateMonitor()._check_host(HOST_FIXTURE[0], owner, False, services)
		assert owner.client.api.pull.call_count == 1, owner.client.api.pull.call_args_list
	finally:
		for name in ("web", "worker", "beat"):
			dcb.save_container_update_status("app:latest", name, None, "h_local")
		_restore_hosts()


def test_a_bot_labelled_for_auto_update_waits_for_the_end_of_the_pass():
	"""
	Updating the bot recreates it. Done where it was found, the hosts after
	its own were never checked in that pass.

	The rest of what updates on its own goes before the message with buttons,
	in one batch, and the bot after it: last of all, since from there it is
	replaced by the new one.
	"""
	_with_hosts(HOST_FIXTURE, unreachable=())
	me = _container("docker-controller-bot", "running", image="dcb:latest")
	me.id = "1" * 64
	me.image.id = "sha256:old"
	me.labels = {dcb.LABEL_AUTO_UPDATE: ""}
	sonarr = _container("sonarr", "running", image="sonarr:latest")
	sonarr.image.id = "sha256:old"
	sonarr.labels = {dcb.LABEL_AUTO_UPDATE: ""}
	plex = _container("plex", "running", image="plex:latest")
	plex.image.id = "sha256:old"
	events = []
	undo = _pretend_to_be(me)
	listed = {"h_local": [me], "h_nas": [plex, sonarr]}
	original = (dcb.DockerManager.list_containers, dcb.update_containers, dcb.find_live_container,
				dcb.runs_latest_image, dcb.DockerUpdateMonitor._announce, dcb.is_own_container)
	dcb.DockerManager.list_containers = lambda self, comando="": listed[self.host_id]
	dcb.update_containers = lambda targets, send=None, **kw: events.append(("batch", [n for _, n in targets]))
	dcb.find_live_container = lambda ref, name: (dcb.manager(dcb.ref_host(ref)), {c.name: c for c in (me, plex, sonarr)}[name])
	dcb.runs_latest_image = lambda ref, name: False
	dcb.DockerUpdateMonitor._announce = lambda self, found, new: events.append(("announce", [n for _, n in found]))
	dcb.is_own_container = lambda host_id=None, container_id=None, container_name=None: container_name == me.name
	try:
		for owner in dcb.managers():
			owner.client.api.pull = lambda repo, tag=None, **kwargs: (events.append(("pull", f"{repo}:{tag}")), [])[1]
			owner.client.images.get = lambda reference: MagicMock(id="sha256:new")
		dcb.DockerUpdateMonitor()._check_fleet(cold_cache=False)
		assert events[-3:] == [("batch", ["sonarr"]), ("announce", ["plex"]), ("batch", [me.name])], events
		assert ("pull", "plex:latest") in events[:-3], events
	finally:
		(dcb.DockerManager.list_containers, dcb.update_containers, dcb.find_live_container,
			dcb.runs_latest_image, dcb.DockerUpdateMonitor._announce, dcb.is_own_container) = original
		for name, image in ((me.name, "dcb:latest"), ("plex", "plex:latest")):
			dcb.save_container_update_status(image, name, None, "h_local")
			dcb.save_container_update_status(image, name, None, "h_nas")
		undo(); _restore_hosts()


def test_one_pass_reports_the_whole_fleet_in_one_message():
	"""
	One message for the fleet rather than one per host: with four machines
	that was four taps to update everything, and the buttons already say which
	host each container is on.

	The names behind those buttons are written from the references themselves,
	which already carry host and name, so nothing is asked of each daemon a
	second time just to fill a cache.
	"""
	_with_hosts(HOST_FIXTURE, unreachable=())
	sent = []
	listed = {
		"h_local": [_container("nginx", "running")],
		"h_nas": [_container("plex", "running")],
	}

	class _Sent:
		"""The little of a Telegram message that the caller reads back."""
		chat = type("Chat", (), {"id": 4405089})()
		message_id = 77

	original = (dcb.DockerManager.list_containers, dcb.send_message, dcb.save_update_data)
	dcb.DockerManager.list_containers = lambda self, comando="": listed[self.host_id]
	dcb.send_message = lambda message="", reply_markup=None, **kwargs: (
		sent.append((message, reply_markup)) or _Sent())
	dcb.save_update_data = lambda *a, **k: None
	try:
		dcb.DockerUpdateMonitor()._check_fleet(cold_cache=False)
		assert len(sent) == 1, sent
		toggles = [c for c in harness.keyboard_callbacks(dcb.buttons.plain_markup(*sent[0])) if c.startswith("toggleUpdate|")]
		assert {dcb.ref_host(c.split("|", 1)[1]) for c in toggles} == {"h_local", "h_nas"}, toggles
		names = {dcb.load_container_name(_Sent.chat.id, _Sent.message_id, c.split("|", 1)[1])
				for c in toggles}
		assert names == {"nginx", "plex"}, names
	finally:
		(dcb.DockerManager.list_containers, dcb.send_message, dcb.save_update_data) = original
		_restore_hosts()

def test_update_state_is_read_from_the_right_host():
	"""
	Two hosts can run a container of the same name. Reading the cache without
	saying which host would show one machine's pending update on the other.
	"""
	_with_hosts(HOST_FIXTURE, unreachable=())
	try:
		store.set("bot.check_updates", True)
		store.set_update_status("h_nas", "nginx", "nginx:1.27", True)
		nginx = _container("nginx", "running", image="nginx:1.27")
		assert dcb.update_available(nginx, "h_nas") is True
		assert dcb.update_available(nginx, "h_local") is False
	finally:
		store.forget_update_status("h_nas", "nginx")
		_restore_hosts()


# ---------------------------------------------------------------------------
# The container pickers
# ---------------------------------------------------------------------------

def _capture_picker(action_type):
	"""Runs a picker with sending stubbed, returning (text, markup)."""
	captured = {}

	class Sent:
		chat = type("Chat", (), {"id": 1})()
		message_id = 2

	original = (dcb.send_message, dcb.save_container_cache, dcb.save_multi_action)
	dcb.send_message = lambda **kwargs: (captured.update(kwargs), Sent())[1]
	dcb.save_container_cache = lambda *a, **k: None
	dcb.save_multi_action = lambda *a, **k: None
	try:
		dcb.send_picker(action_type)
	finally:
		dcb.send_message, dcb.save_container_cache, dcb.save_multi_action = original
	return captured.get("message", ""), captured.get("reply_markup")


def test_a_picker_offers_containers_from_every_host():
	_with_hosts(HOST_FIXTURE, unreachable=())
	fake = {
		"h_local": [_container("nginx", "running")],
		"h_nas": [_container("plex", "running")],
	}
	original = dcb.DockerManager.list_containers
	dcb.DockerManager.list_containers = lambda self, comando="": fake[self.host_id]
	try:
		text, markup = _capture_picker("Stop")
		callbacks = harness.keyboard_callbacks(markup)
		assert "pickHost|Stop|h_local" in callbacks, callbacks
		assert "pickHost|Stop|h_nas" in callbacks, callbacks
	finally:
		dcb.DockerManager.list_containers = original
		_restore_hosts()


def test_no_host_level_when_only_one_host_can_offer_anything():
	"""
	A host button leading to a single container is a tap that disambiguates
	nothing. /run with one stopped container on one machine should go straight
	to it.
	"""
	_with_hosts(HOST_FIXTURE, unreachable=())
	fake = {
		"h_local": [_container("nginx", "running")],       # nada que arrancar
		"h_nas": [_container("plex", "exited")],           # el único candidato
	}
	original = dcb.DockerManager.list_containers
	dcb.DockerManager.list_containers = lambda self, comando="": fake[self.host_id]
	try:
		text, markup = _capture_picker("Run")
		callbacks = harness.keyboard_callbacks(markup)
		assert not any(c.startswith("pickHost") for c in callbacks), callbacks
		assert any(c == "run|h_nas:" + dcb.ref_id(c) for c in callbacks if c.startswith("run|")), callbacks
		# Con varios hosts configurados, el prompt dice de cuál se trata.
		assert "nas" in text, text
	finally:
		dcb.DockerManager.list_containers = original
		_restore_hosts()


def test_a_single_host_picker_names_no_host():
	"""The golden rule again: one host means the menu reads as it always did."""
	_with_hosts([HOST_FIXTURE[0]], unreachable=())
	original = dcb.DockerManager.list_containers
	dcb.DockerManager.list_containers = lambda self, comando="": [_container("plex", "exited")]
	try:
		text, markup = _capture_picker("Run")
		assert "🖥️" not in text, text
		assert not any(c.startswith("pickHost") for c in harness.keyboard_callbacks(markup))
	finally:
		dcb.DockerManager.list_containers = original
		_restore_hosts()


def test_a_picker_with_nothing_anywhere_says_so():
	_with_hosts(HOST_FIXTURE, unreachable=())
	original = dcb.DockerManager.list_containers
	dcb.DockerManager.list_containers = lambda self, comando="": [_container("nginx", "running")]
	try:
		text, markup = _capture_picker("Run")   # nada parado en ningún host
		assert markup is None, "no debe haber teclado si no hay nada que ofrecer"
		assert text, "y sí un mensaje explicándolo"
	finally:
		dcb.DockerManager.list_containers = original
		_restore_hosts()


def _capture_send(call, *args, **kwargs):
	"""Runs something that sends one message and returns the text it sent."""
	captured = {}
	original = dcb.send_message
	dcb.send_message = lambda message="", reply_markup=None, **kw: captured.setdefault(
		"message", message) and None
	try:
		call(*args, **kwargs)
	finally:
		dcb.send_message = original
	return captured.get("message", "")


def test_a_question_about_one_container_says_which_host_it_is_on():
	"""
	Two machines can hold a container of the same name, and this one deletes
	it. The name alone is not enough to know what is about to go.
	"""
	_with_hosts(HOST_FIXTURE, unreachable=())
	try:
		asked = _capture_send(dcb.confirm_delete, "h_nas:abc12", "nginx")
		assert "nas" in asked, asked
		assert "nginx" in asked, asked
	finally:
		_restore_hosts()


def test_the_same_question_names_no_host_when_there_is_only_one():
	"""
	The golden rule. With one host the text has to be exactly what it was
	before hosts existed — not merely similar.
	"""
	_with_hosts([HOST_FIXTURE[0]], unreachable=())
	try:
		asked = _capture_send(dcb.confirm_delete, "h_local:abc12", "nginx")
		assert asked == i18n.get_text("confirm_delete", "nginx"), asked
	finally:
		_restore_hosts()


# What to hand each callback that takes a `value`, since the shape depends on
# the callback: most want a host id, a couple want a setting.
_VALUE_FOR = {"hostUpdates": "host", "settingsHostTest": "host",
	"pickHost": "host", "portsHost": "host", "pruneHost": "host", "prune": "host",
	"settingsHost": "host", "settingsHostRename": "host", "settingsHostRemove": "host",
	"generatePort": "host", "checkPort": "host",
	# Deliberately a host that is not registered: this one actually removes.
	"settingsHostRemoveConfirm": "h_nonexistent",
	"settingsSetColumns": "2", "settingsSetLanguage": "ES",
	"startCategory": "system", "startCommand": "list",
}

_ARG_FOR = {
	"containerName": "nginx", "action": "prune Images",
	"field": "cron", "scheduleId": "1", "commandId": "cmd1", "tag": "latest",
	"originalMessageId": "42", "containerIdx": "0",
}


def test_schedules_are_written_atomically():
	"""
	A json.dump straight onto the real path leaves a truncated file if the
	power goes at the wrong moment, and what is lost is every task the user
	set up. The rest of the project writes through store for this reason; this
	file had been left behind.
	"""
	import ast

	source = io.open(os.path.join(harness.SRC, "schedule_manager.py"),
						encoding="utf-8").read()
	tree = ast.parse(source)
	writers = [n for n in ast.walk(tree)
				if isinstance(n, ast.FunctionDef) and n.name.startswith(("_write", "_ensure"))]
	assert writers, "no se encuentran los escritores"
	for writer in writers:
		# El docstring habla de open() a propósito; lo que importa es el código.
		code = "\n".join(ast.unparse(statement) for statement in writer.body
							if not (isinstance(statement, ast.Expr)
									and isinstance(statement.value, ast.Constant)))
		assert "store.write_document" in code, f"{writer.name} no escribe por store:\n{code}"
		assert "open(" not in code, f"{writer.name} escribe sobre el fichero real:\n{code}"


def test_an_absurd_mute_does_not_silence_the_bot_for_good():
	"""
	`/mute 999999999999999999999` passed the only check there was — that it
	parses as an integer — and then killed the timer that gives the bot its
	voice back with an OverflowError, inside that timer's own thread. The
	command answered normally, the mute was applied, and nothing was ever
	going to undo it.

	A scheduled mute reaches the same place with whatever minutes the stored
	task carries, which is why the clamp is in mute() and not only in the
	command.
	"""
	# En el espacio de nombres de commands: cmd_mute importó send_message al
	# suyo, así que sustituirlo en core no lo intercepta.
	original = (commands.send_message, dcb.send_message, dcb.delete_message)
	messages = []
	commands.send_message = lambda message="", **kw: messages.append(message) or None
	dcb.send_message = lambda message="", **kw: messages.append(message) or None
	dcb.delete_message = lambda *a, **k: None
	try:
		for hostile in ("999999999999999999999", "-5", "abc", ""):
			messages.clear()
			commands.cmd_mute(user_id=1, chat_id=1, argument=hostile)
			assert not dcb.is_muted(), f"{hostile!r} ha silenciado el bot"
			assert messages, f"{hostile!r} no ha dicho nada"

		# mute() itself clamps, because a stored schedule reaches it directly.
		dcb.mute(10 ** 20)
		assert store.state_get("mute_until") - time.time() <= dcb.MUTE_MAX_MINUTES * 60 + 5
		dcb.mute("no es un número")   # no debe lanzar

		# And a sane one still works.
		dcb.mute(30)
		assert dcb.is_muted()
	finally:
		commands.send_message, dcb.send_message, dcb.delete_message = original
		dcb.unmute()


def test_the_host_is_always_on_the_line_under_the_first():
	"""
	It came before some messages, after others and on the same line in others:
	three places to look for the same thing.
	"""
	keys = ("stopped_container", "stopping", "prune_nothing", "restarting_project", "confirm_prune_builds",
			"error_starting_container", "restart_a_container", "exec_output_attached", "checking_project_updates")
	try:
		_with_hosts(HOST_FIXTURE, unreachable=())
		for key in keys:
			for shown in (dcb.buttons.plain_html, lambda text: dcb.buttons.rich_html(text).replace("</h2>", "\n").replace("</h3>", "\n").replace("<br>", "\n")):
				lines = [line for line in re.sub(r"<[^>]+>", "", shown(dcb.host_label("h_nas") + i18n.get_text(key, "x", "y"))).split("\n") if line]
				first = re.sub(r"<[^>]+>", "", i18n.get_text(key, "x", "y").split("\n")[0])
				assert lines[:2] == [first, "🖥️ nas"] or lines[1].startswith("🖥️ nas"), (key, lines)
				assert lines[0] == first, (key, lines)
		# And nothing at all with one host, which is as it was before there were any.
		_with_hosts([HOST_FIXTURE[0]], unreachable=())
		assert dcb.host_label("h_local") == dcb.host_line("h_local") == ""
	finally:
		_restore_hosts()


def test_the_update_result_carries_its_host_and_the_failure_keeps_the_prefix():
	"""
	A success is laid out like every list of updates: under its host when
	there is more than one, with its versions below. A failure ends in "check
	the bot's logs", where a clause tacked on afterwards reads wrong, so it
	keeps the prefix. The success is recognised by comparing against the same
	get_text that produces it, so the two cannot drift.
	"""
	import inspect
	source = inspect.getsource(dcb._perform_container_update)
	assert 'result == get_text("updated_container", container_name)' in source, source
	assert "update_result_text(" in source, source
	assert 'f"{label}{result}"' in source, "el fallo ya no lleva el prefijo"
	_with_hosts(HOST_FIXTURE, unreachable=())
	try:
		text = dcb.update_result_text("h_nas", "plex", "1.0", "1.1")
	finally:
		_restore_hosts()
	assert text == (i18n.get_text("updated_one") + "\n🖥️ <b>nas</b>\n<table>\n<tr><td>plex</td><td>1.0 → <b>1.1</b></td></tr>\n</table>"), text
	single = dcb.update_result_text("h_local", "plex")
	assert single == i18n.get_text("updated_one") + "\n" + _named("plex"), single


def test_the_queue_gives_up_on_what_telegram_will_refuse_again():
	"""
	The queue is serial and it slept between retries: 1s then 2s. A message
	that is gone —the user closed the menu, or the bot deleted it— cannot be
	edited or deleted by definition, so those three seconds were spent to get
	the same answer while every other message waited behind them.
	"""
	import message_queue as mq

	calls = []

	def always_missing(*args, **kwargs):
		calls.append(1)
		raise Exception("Bad Request: message to edit not found")

	queue = mq.MessageQueue(delay_between_messages=0)
	try:
		started = time.monotonic()
		assert queue.add_message(always_missing, wait_for_result=True) is None
		spent = time.monotonic() - started
		assert len(calls) == 1, f"lo ha intentado {len(calls)} veces"
		assert spent < 1, f"ha tardado {spent:.1f}s, así que ha dormido"
	finally:
		queue.shutdown()


def test_the_queue_waits_for_the_connection_to_come_back():
	"""
	Five attempts were ten seconds: whatever happened while the router
	restarted was lost, with only a line in the log. Not one that may have
	been delivered already.
	"""
	import message_queue as mq
	import requests

	slept, calls = [], []
	original = mq.time.sleep
	queue = mq.MessageQueue(delay_between_messages=0)

	def fails(until, error):
		def call():
			calls.append(1)
			if sum(slept) < until:
				raise error
			return "sent"
		return call
	try:
		mq.time.sleep = slept.append
		down = requests.exceptions.ConnectionError("Failed to establish a new connection: [Errno 111] Connection refused")
		run = lambda func, idempotent: queue._execute_message({"func": func, "args": (), "kwargs": {}, "idempotent": idempotent})
		assert run(fails(60, down), False) == "sent" and 60 <= sum(slept) <= 75, slept
		slept.clear(); calls.clear()
		assert run(fails(10_000, down), False) is None
		assert mq.RATE_LIMIT_BUDGET_SECONDS - 10 <= sum(slept) <= mq.RATE_LIMIT_BUDGET_SECONDS + 15, slept
		slept.clear(); calls.clear()
		assert run(fails(60, requests.exceptions.ConnectionError("Read timed out.")), False) is None and len(calls) == 1
	finally:
		mq.time.sleep = original
		queue.shutdown()


def test_the_queue_gives_up_on_any_request_telegram_rejects():
	"""
	A user who never opened a chat with the bot answers 403 for good, and so
	does a message Telegram cannot parse. Retried with sleeps, each one held
	every other message about ten seconds: a non-administrator pressing a
	button in the group was enough to freeze the bot for everyone.
	"""
	import message_queue as mq
	import telebot

	rejected = [
		(403, "Forbidden: bot can't initiate conversation with a user"),
		(400, "Bad Request: can't parse entities: Unsupported start tag"),
		(400, "Bad Request: message is too long"),
	]
	queue = mq.MessageQueue(delay_between_messages=0)
	try:
		for code, description in rejected:
			calls = []

			def refuse(*args, **kwargs):
				calls.append(1)
				raise telebot.apihelper.ApiTelegramException(
					"sendMessage", None, {"error_code": code, "description": description})

			assert queue.add_message(refuse, wait_for_result=True, idempotent=False) is None
			assert len(calls) == 1, f"{description}: {len(calls)} intentos"

		# A gateway error is Telegram's side, and passes: that one is retried.
		calls = []

		def bad_gateway(*args, **kwargs):
			calls.append(1)
			if len(calls) < 2:
				raise telebot.apihelper.ApiTelegramException(
					"sendMessage", None, {"error_code": 502, "description": "Bad Gateway"})
			return "enviado"

		assert queue.add_message(bad_gateway, wait_for_result=True) == "enviado"
		assert len(calls) == 2, calls
	finally:
		queue.shutdown()


def test_the_queue_still_retries_a_rate_limit():
	"""The backoff is the whole point of the queue; only the futile part goes."""
	import message_queue as mq

	calls = []

	def rate_limited(*args, **kwargs):
		calls.append(1)
		if len(calls) < 2:
			raise Exception("Too Many Requests: retry after 1")
		return "enviado"

	queue = mq.MessageQueue(delay_between_messages=0)
	try:
		assert queue.add_message(rate_limited, wait_for_result=True) == "enviado"
		assert len(calls) == 2, calls
	finally:
		queue.shutdown()


def test_the_queue_does_not_resend_after_a_read_timeout():
	"""
	A read timeout leaves it unknown whether Telegram published the message:
	the request went out and only the answer was lost. Sending it again is
	what put two identical "updates available" messages a minute apart in the
	chat, and only the second one had working buttons.
	"""
	import message_queue as mq

	calls = []

	def times_out(*args, **kwargs):
		calls.append(1)
		raise Exception("HTTPSConnectionPool(host='api.telegram.org', port=443): Read timed out. (read timeout=30)")

	queue = mq.MessageQueue(delay_between_messages=0)
	try:
		assert queue.add_message(times_out, wait_for_result=True, idempotent=False) is None
		assert len(calls) == 1, f"lo ha enviado {len(calls)} veces"
	finally:
		queue.shutdown()


def test_the_queue_still_retries_a_timeout_that_is_safe_to_repeat():
	"""An edit or a delete repeated lands the same, so those keep retrying."""
	import message_queue as mq

	calls = []

	def times_out_once(*args, **kwargs):
		calls.append(1)
		if len(calls) < 2:
			raise Exception("Read timed out. (read timeout=30)")
		return "editado"

	queue = mq.MessageQueue(delay_between_messages=0)
	try:
		assert queue.add_message(times_out_once, wait_for_result=True) == "editado"
		assert len(calls) == 2, calls
	finally:
		queue.shutdown()


def test_sends_are_marked_as_not_safe_to_repeat():
	"""The queue only holds back what the call sites say publishes something."""
	import inspect
	for fn in (dcb.send_message, dcb.send_document):
		assert "idempotent=False" in inspect.getsource(fn), fn.__name__


def test_a_retried_document_is_sent_from_the_start():
	"""The queue retries with the same file object; it must not arrive empty."""
	import io
	read = []

	class FakeBot:
		def send_document(self, chat_id, document=None, **kwargs):
			read.append(document.read())
			if len(read) < 2:
				raise Exception("Bad Gateway")

	original = dcb.bot
	dcb.bot = FakeBot()
	try:
		document = io.BytesIO(b"contenido")
		for _ in range(2):
			try:
				dcb._send_document_direct(1, document, None, None, "html")
			except Exception:
				pass
	finally:
		dcb.bot = original
	assert read == [b"contenido", b"contenido"], read


def _press_every_button_through_the_dispatcher():
	"""
	Sends a synthetic press for every callback through button_controller, and
	returns (which handlers actually ran, which raised).

	Through the dispatcher and not straight at the handler, because the
	dispatcher does real work first: it checks the caller, resolves the host
	from the reference, looks the container name up in the cache, re-resolves a
	stale id against the live container, and turns a project hash back into a
	name. None of that was exercised by calling handlers directly.

	It also reports what ran, which matters: the first version of this test
	pressed as user 1, every press bounced off the "not an administrator"
	guard, and it reported a very green nothing.
	"""
	admin = int(str(dcb.TELEGRAM_ADMIN).split(",")[0])
	local = dcb.host_registry.local_host_id()
	assert dcb.is_admin(admin), "el fixture no es administrador, no se probaría nada"
	project_hash = dcb.register_project_hash("media", local)

	values = dict(_VALUE_FOR, generatePort="host", checkPort="host")
	arguments = dict(_ARG_FOR, containerName=project_hash)

	ran, broken = set(), []
	specs = callback_registry.specs()
	original = {name: spec.handler for name, spec in specs.items()}

	def watched(name, handler):
		def wrapper(ctx):
			ran.add(name)
			return handler(ctx)
		return wrapper

	for name, spec in specs.items():
		spec.handler = watched(name, spec.handler)
	try:
		for name in sorted(specs):
			parts = [name]
			for param in specs[name].params:
				if param == "value":
					value = values.get(name, "x")
					parts.append(local if value == "host" else value)
				elif param == "containerId":
					parts.append(f"{local}:abc12")
				else:
					parts.append(arguments.get(param, "x"))
			data = "|".join(str(part) for part in parts)
			assert len(data.encode()) <= 64, f"{name}: {len(data.encode())} bytes de callback_data"
			press = MagicMock()
			press.data, press.id = data, "q1"
			# In the admin's private chat: buttons are only taken where commands are.
			press.message.id = press.message.message_id = 2
			press.message.chat.id, press.message.chat.type = admin, "private"
			press.message.date, press.message.edit_date = int(time.time()), None
			press.from_user.id, press.from_user.username = admin, "test"
			# The names saved as the menus save them, again for every press: a
			# press that closes its message forgets them. Without them only the
			# five characters of the ID are left, and a stub container has no
			# creation date to tell it from one created after the message.
			dcb.save_container_refs(admin, 2, [(f"{local}:abc12", "nginx")])
			try:
				dcb.button_controller(press)
			except Exception as e:
				broken.append((name, e))
	finally:
		for name, handler in original.items():
			specs[name].handler = handler
		dcb.clear_container_cache(admin, 2)
	return ran, broken


def test_every_button_works_pressed_through_the_dispatcher():
	"""
	The other button test calls handlers directly. This one goes in the front
	door, so the dispatcher's own work is covered too — and it asserts that
	every handler was actually reached, because a press that stops earlier
	proves nothing.
	"""
	nginx = _container("nginx", "running", image="nginx:1.27")
	nginx.id = "abc12abc12"
	undo, restore = _quiet_bot(), _snapshot_settings()
	originals = (dcb.find_container_id_on_host, dcb.DockerManager.list_containers,
					dcb.DockerManager.container_named)
	dcb.find_container_id_on_host = lambda host_id, name: "abc12"
	dcb.DockerManager.list_containers = lambda self, comando="": [nginx]
	dcb.DockerManager.container_named = lambda self, name: nginx
	try:
		ran, broken = _press_every_button_through_the_dispatcher()
	finally:
		(dcb.find_container_id_on_host, dcb.DockerManager.list_containers,
			dcb.DockerManager.container_named) = originals
		undo(); restore()

	assert not broken, "botones que revientan por el despachador:\n" + "\n".join(
		f"  {name}: {type(e).__name__}: {e}" for name, e in broken)
	missing = sorted(set(callback_registry.specs()) - ran)
	assert not missing, f"estos handlers no llegaron a ejecutarse: {missing}"


def test_the_starting_message_reports_the_hosts_it_reached():
	"""
	It used to report two of the eight settings — update checking and
	multi-selection — because those were 4.x's two environment variables. A
	menu preference has no business in a boot report, and the rest is one tap
	away in /settings.

	What only a boot report can tell you, and what is most likely to be wrong
	after a change, is whether the bot reached your machines. So that is the
	body of it now.
	"""
	import host_registry

	_with_hosts(HOST_FIXTURE, unreachable=())
	original = (dcb.DockerManager.list_containers, host_registry.status_snapshot)
	dcb.DockerManager.list_containers = lambda self, comando="": [
		_container("nginx", "running"), _container("plex", "exited")]
	host_registry.status_snapshot = lambda *a, **k: {"h_local": (True, ""), "h_nas": (False, "timeout")}
	try:
		message = dcb.build_starting_message()
		assert "casa" in message, message
		assert "nas" in message, message
		# The one that answered shows its count; the one that did not says so.
		assert f"<td><b>casa</b></td><td>{i18n.get_text('starting_host_up')}</td><td>{i18n.get_text('containers_count', 2)}</td>" in message, message
		assert f"<td><b>nas</b></td><td>{i18n.get_text('starting_host_silent')}</td><td></td>" in message, message
		assert "<th>" not in message, message
		_assert_telegram_html(message, "arranque")
		# And the setting that belongs here, with its interval.
		assert i18n.get_text("starting_updates_on",
								dcb._format_interval(store.get("bot.check_update_every_hours"))) in message
		# Not the ones that do not.
		assert i18n.get_text("multi_selection") not in message, message
	finally:
		dcb.DockerManager.list_containers, host_registry.status_snapshot = original
		_restore_hosts()


def test_the_starting_message_says_nothing_about_hosts_with_one_host():
	"""The golden rule, on the very first thing the bot ever says."""
	import host_registry

	_with_hosts([HOST_FIXTURE[0]], unreachable=())
	original = dcb.DockerManager.list_containers
	dcb.DockerManager.list_containers = lambda self, comando="": [
		_container("nginx", "running"), _container("plex", "exited")]
	try:
		message = dcb.build_starting_message()
		assert "casa" not in message, message
		assert "🖥" not in message, message
		assert i18n.get_text("starting_containers", 2, 1, 1) in message, message
	finally:
		dcb.DockerManager.list_containers = original
		_restore_hosts()


def test_the_starting_message_says_when_a_file_could_not_be_read():
	"""The bot comes up with the user's hosts missing; the log is not where anyone looks."""
	_with_hosts([HOST_FIXTURE[0]], unreachable=())
	original = dcb.DockerManager.list_containers
	dcb.DockerManager.list_containers = lambda self, comando="": []
	original_reason = store._settings_unreadable
	original_aside = dcb.schedule_manager.set_aside
	try:
		store._settings_unreadable = "Expecting property name: line 1 column 27 <x>"
		dcb.schedule_manager.set_aside = "/app/config/schedules.json.corrupt-20261002-093000"
		message = dcb.build_starting_message()
		assert "line 1 column 27 &lt;x&gt;" in message, message
		assert dcb.schedule_manager.set_aside in message, message
	finally:
		store._settings_unreadable = original_reason
		dcb.schedule_manager.set_aside = original_aside
		dcb.DockerManager.list_containers = original
		_restore_hosts()

	previous = store._persistent
	store._persistent = True
	try:
		message = dcb.build_starting_message()
		assert "⚠️" not in message, message
	finally:
		store._persistent = previous


def test_a_dead_host_does_not_hold_the_starting_message():
	"""
	Reachability comes from the parallel snapshot with a deadline, not from
	listing each host in turn: an unplugged machine would otherwise hold the
	message — and with it the start of polling — for its whole timeout.
	"""
	import ast
	import inspect

	source = inspect.getsource(dcb.build_starting_message)
	assert "containers_by_host" in source, source
	assert "hosts_with_containers(list_deadline_seconds=" in inspect.getsource(dcb.containers_by_host)
	tree = ast.parse(source.replace("\ndef ", "\ndef ", 1).strip())
	calls = [ast.unparse(n.func) for n in ast.walk(tree) if isinstance(n, ast.Call)]
	assert "host_registry.hosts" in calls, calls


def _pretend_to_be(container, host_id="h_local"):
	"""Makes core believe it is running as `container`, and returns the undo."""
	dcb.forget_own_container()
	original = dcb.own_container_ids
    # noqa
	dcb.own_container_ids = lambda *a, **k: [container.id]

	def undo():
		dcb.own_container_ids = original
		dcb.forget_own_container()
	return undo


def test_the_bot_recognises_itself_by_id_and_not_by_name():
	"""
	CONTAINER_NAME matched on the name, so a container called the same on
	another machine was mistaken for the bot. On the update path that meant
	pressing update on a remote namesake ran the *self*-updater against the
	local container.
	"""
	_with_hosts(HOST_FIXTURE, unreachable=())
	me = _container("docker-controller-bot", "running")
	me.id = "1" * 64
	twin = _container("docker-controller-bot", "running")   # mismo nombre, otra máquina
	twin.id = "2" * 64
	undo = _pretend_to_be(me)
	original = dcb.DockerManager.list_containers
	dcb.DockerManager.list_containers = lambda self, comando="": [me]
	try:
		for owner in dcb.managers():
			owner.client.containers.get = lambda _id, _me=me: _me
		assert dcb.is_own_container("h_local", me.id, me.name) is True
		# El gemelo remoto no soy yo, ni por nombre ni por id.
		assert dcb.is_own_container("h_nas", twin.id, twin.name) is False
		assert dcb.is_own_container("h_nas", me.id, me.name) is False
	finally:
		dcb.DockerManager.list_containers = original
		undo(); _restore_hosts()


def test_the_safeguards_refuse_only_the_real_one():
	"""
	Stop, restart, start and delete all refuse to act on the bot. Refusing on
	a namesake elsewhere was the other half of the same mistake: that machine's
	container could not be managed at all.
	"""
	_with_hosts(HOST_FIXTURE, unreachable=())
	me = _container("docker-controller-bot", "running")
	me.id = "1" * 64
	undo = _pretend_to_be(me)
	original = dcb.DockerManager.list_containers
	dcb.DockerManager.list_containers = lambda self, comando="": [me]
	try:
		for owner in dcb.managers():
			owner.client.containers.get = lambda _id, _me=me: _me
		local, remote = dcb.manager("h_local"), dcb.manager("h_nas")
		refusal = i18n.get_text("error_can_not_do_that")
		for method in ("stop_container", "restart_container", "start_container"):
			assert getattr(local, method)(me.id, me.name) == refusal, method
			assert getattr(remote, method)(me.id, me.name) != refusal, method
		assert local.delete(me.id, me.name) == refusal
	finally:
		dcb.DockerManager.list_containers = original
		undo(); _restore_hosts()


def test_without_an_id_it_falls_back_to_the_name_on_the_local_host_only():
	"""
	Detection can fail on a runtime that lays /proc out differently. Then the
	name is all there is — and it still must not match a namesake elsewhere.
	"""
	_with_hosts(HOST_FIXTURE, unreachable=())
	dcb.forget_own_container()
	original = dcb.own_container_ids
	dcb.own_container_ids = lambda *a, **k: []
	try:
		assert dcb.own_container() is None
		name = dcb.CONTAINER_NAME
		if name:
			assert dcb.is_own_container("h_local", None, name) is True
			assert dcb.is_own_container("h_nas", None, name) is False
		assert dcb.is_own_container("h_local", None, "cualquier-otro") is False
	finally:
		dcb.own_container_ids = original
		dcb.forget_own_container()
		_restore_hosts()


def test_a_daemon_that_cannot_be_asked_is_not_remembered_as_an_answer():
	"""
	Any failure asking about the candidate was taken as "not a container" and
	cached for the life of the process. A daemon restarting at the wrong
	moment left the bot unable to recognise itself until it was recreated.
	"""
	import docker
	_with_hosts([HOST_FIXTURE[0]], unreachable=())
	me = _container("docker-controller-bot", "running")
	me.id = "1" * 64
	undo = _pretend_to_be(me)
	answers = [Exception("Connection aborted"), me]

	def get(_id):
		answer = answers.pop(0)
		if isinstance(answer, Exception):
			raise answer
		return answer

	try:
		dcb.manager("h_local").client.containers.get = get
		assert dcb.own_container() is None
		assert dcb.own_container() == ("h_local", me.id, me.name)

		# A daemon that says "no such container" is an answer, and is kept.
		dcb.forget_own_container()
		calls = []
		dcb.manager("h_local").client.containers.get = lambda _id: calls.append(1) or (_ for _ in ()).throw(
			docker.errors.NotFound("no such container"))
		assert dcb.own_container() is None
		assert dcb.own_container() is None
		assert len(calls) == 1, calls
	finally:
		undo(); _restore_hosts()


def test_the_identity_is_resolved_once():
	"""
	A process cannot move to another container halfway through its life, and
	this is read on every button press: /proc and the daemon get asked once.
	"""
	dcb.forget_own_container()
	reads = []
	original = dcb.own_container_ids
	dcb.own_container_ids = lambda *a, **k: reads.append(1) or []
	try:
		for _ in range(5):
			dcb.own_container()
		assert len(reads) == 1, f"ha leído /proc {len(reads)} veces"
	finally:
		dcb.own_container_ids = original
		dcb.forget_own_container()


def test_the_crown_marks_only_the_real_bot_container():
	"""
	The 👑 in a listing says "this one is me". It was decided by name, so with
	two machines a container called the same on the other one wore the crown
	too — and the bot's own line and its impostor's were indistinguishable.
	"""
	_with_hosts(HOST_FIXTURE, unreachable=())
	me = _container("docker-controller-bot", "running")
	me.id = "1" * 64
	twin = _container("docker-controller-bot", "running")
	twin.id = "2" * 64
	undo = _pretend_to_be(me)
	original = dcb.DockerManager.list_containers
	dcb.DockerManager.list_containers = lambda self, comando="": [me]
	try:
		for owner in dcb.managers():
			owner.client.containers.get = lambda _id, _me=me: _me
		assert dcb.get_status_emoji(me.status, me.name, me, "h_local") == "👑"
		# El gemelo de la otra máquina lleva su estado, no la corona.
		assert dcb.get_status_emoji(twin.status, twin.name, twin, "h_nas") == "🟢"
	finally:
		dcb.DockerManager.list_containers = original
		undo(); _restore_hosts()


def test_a_daemon_that_answers_anything_is_not_believed():
	"""
	own_container() asks the daemon to confirm a candidate id, and used to
	believe whatever came back. That is fine against a real daemon and wrong
	against anything else: a stand-in that answers every lookup made the bot
	think it was *every* container, so `exclude_own` emptied every menu and
	nothing could be managed.

	Which is exactly what happened, and only inside a container — on a Mac
	there is no /proc/self/mountinfo, so there was no candidate to confirm and
	the whole path was skipped. Four picker tests passed on the laptop and
	failed in the image.
	"""
	from unittest.mock import MagicMock as Anything

	_with_hosts(HOST_FIXTURE, unreachable=())
	dcb.forget_own_container()
	original = dcb.own_container_ids
	dcb.own_container_ids = lambda *a, **k: ["a" * 64]
	try:
		for owner in dcb.managers():
			owner.client.containers.get = lambda _id: Anything()
		assert dcb.own_container() is None, "se ha creído a un doble"
		# Y por tanto nada es el bot, en vez de todo serlo.
		nginx = _container("nginx", "running")
		assert dcb.is_own_container("h_local", nginx.id, nginx.name) is False
	finally:
		dcb.own_container_ids = original
		dcb.forget_own_container()
		_restore_hosts()


def test_a_daemon_that_answers_the_wrong_container_is_not_believed():
	"""The id that comes back has to be the id that was asked about."""
	_with_hosts(HOST_FIXTURE, unreachable=())
	dcb.forget_own_container()
	other = _container("otro", "running")
	other.id = "f" * 64
	original = dcb.own_container_ids
	dcb.own_container_ids = lambda *a, **k: ["a" * 64]
	try:
		for owner in dcb.managers():
			owner.client.containers.get = lambda _id, _o=other: _o
		assert dcb.own_container() is None, "ha aceptado otro contenedor como propio"
	finally:
		dcb.own_container_ids = original
		dcb.forget_own_container()
		_restore_hosts()


def test_everything_still_works_with_no_container_name_at_all():
	"""
	The new default: no CONTAINER_NAME anywhere, identity worked out from
	/proc. The suite runs outside a container so the variable is set in the
	harness to keep the fallback under test — this is the other half, and it
	is what a fresh 5.0.0 install actually looks like.
	"""
	_with_hosts([HOST_FIXTURE[0]], unreachable=())
	me = _container("cualquier-nombre", "running")
	me.id = "9" * 64
	previous_name = dcb.CONTAINER_NAME
	undo = _pretend_to_be(me)
	original = dcb.DockerManager.list_containers
	dcb.DockerManager.list_containers = lambda self, comando="": [me, _container("nginx", "running")]
	dcb.CONTAINER_NAME = None
	try:
		for owner in dcb.managers():
			owner.client.containers.get = lambda _id, _me=me: _me
		# Se identifica sin la variable...
		assert dcb.own_container() == ("h_local", me.id, me.name)
		assert dcb.own_container_name() == "cualquier-nombre"
		# ...las salvaguardas funcionan...
		local = dcb.manager("h_local")
		refusal = i18n.get_text("error_can_not_do_that")
		assert local.stop_container(me.id, me.name) == refusal
		assert local.delete(me.id, me.name) == refusal
		# ...y otro contenedor sigue siendo gestionable.
		assert local.stop_container("abc12", "nginx") != refusal
		# El guarda de arranque no se queja, porque no hay nada de qué.
		dcb.check_own_container()
		# Y el mensaje de arranque usa el nombre averiguado.
		assert "cualquier-nombre" in dcb.build_starting_message()
	finally:
		dcb.CONTAINER_NAME = previous_name
		dcb.DockerManager.list_containers = original
		undo(); _restore_hosts()


def test_the_old_volume_is_pointed_out_where_it_will_be_read():
	"""
	Moving from /app/schedule to /app/config cannot be done for the user: with
	only the old path mapped, the new one is inside the image, so copying the
	files there would leave them somewhere the next recreate deletes. The
	volume mapping *is* the migration, and only its owner can change it.

	So the bot's job is to ask, once, somewhere it will be seen. A DEBUG line
	saying "when convenient" — which is what this was — is a line nobody reads
	and a change nobody makes.
	"""
	previous = store._legacy_root_in_use, store._persistent
	original = dcb.DockerManager.list_containers
	dcb.DockerManager.list_containers = lambda self, comando="": [_container("nginx", "running")]
	try:
		store._persistent = True
		store._legacy_root_in_use = False
		assert store.LEGACY_ROOT not in dcb.build_starting_message()

		store._legacy_root_in_use = True
		message = dcb.build_starting_message()
		assert store.LEGACY_ROOT in message, message
		assert store.CONFIG_ROOT in message, message
	finally:
		store._legacy_root_in_use, store._persistent = previous
		dcb.DockerManager.list_containers = original


def test_the_starting_message_says_what_to_change_in_the_compose():
	"""
	Each edit only the compose's owner can make is asked for where it will be
	read. Without a volume that is the only thing said: the old path would not
	help, and the settings are seeded again on every start, so "imported" would
	come back on every one.
	"""
	previous = (store._legacy_root_in_use, store._persistent, dcb._migration)
	original = dcb.DockerManager.list_containers
	dcb.DockerManager.list_containers = lambda self, comando="": [_container("nginx", "running")]
	try:
		store._legacy_root_in_use = True
		dcb._migration = previous[2]._replace(imported=["LANGUAGE"], ignored=["LANGUAGE", "BUTTON_COLUMNS"])

		store._persistent = False
		message = dcb.build_starting_message()
		assert i18n.get_text("starting_not_persistent", store.CONFIG_ROOT) in message, message
		assert store.LEGACY_ROOT not in message, message
		assert i18n.get_text("starting_env_imported") not in message, message
		assert "BUTTON_COLUMNS" not in message, message

		store._persistent = True
		message = dcb.build_starting_message()
		assert "starting_not_persistent" not in message
		legacy = i18n.get_text("starting_legacy_volume", store.LEGACY_ROOT, store.CONFIG_ROOT)
		imported = i18n.get_text("starting_env_imported")
		assert legacy in message and imported in message, message
		# The path first: it is the edit that matters.
		assert message.index(legacy) < message.index(imported), message
		assert i18n.get_text("starting_env_ignored_many",
								"<code>LANGUAGE</code>, <code>BUTTON_COLUMNS</code>") in message, message

		dcb._migration = previous[2]._replace(imported=[], ignored=["LANGUAGE"])
		message = dcb.build_starting_message()
		assert i18n.get_text("starting_env_ignored", "<code>LANGUAGE</code>") in message, message
		assert imported not in message, message
	finally:
		store._legacy_root_in_use, store._persistent, dcb._migration = previous
		dcb.DockerManager.list_containers = original


def _press_every_command(**arguments):
	"""Runs every command with the given arguments; returns the ones that raised."""
	broken = []
	for name in sorted(n for n in dir(commands) if n.startswith("cmd_")):
		try:
			getattr(commands, name)(user_id=1, chat_id=1, **arguments)
		except Exception as e:
			broken.append((name, e))
	return broken


def test_every_command_runs_in_its_three_shapes():
	"""
	Eighteen of the twenty-one commands were never called by any test. Each one
	answers in three shapes — bare for a menu, with a container to act
	directly, and with a typed argument — and only the bare one had ever run.
	"""
	local = dcb.host_registry.local_host_id()
	undo, restore = _quiet_bot(), _snapshot_settings()
	try:
		shapes = {
			"sin argumentos": {},
			"con contenedor": {"container_id": f"{local}:abc12", "container_name": "nginx"},
			"con argumento": {"argument": "nginx"},
		}
		broken = {label: _press_every_command(**args) for label, args in shapes.items()}
	finally:
		undo(); restore()
	problems = [f"  {label}: {name}: {type(e).__name__}: {e}"
				for label, items in broken.items() for name, e in items]
	assert not problems, "comandos que revientan:\n" + "\n".join(problems)


def _type_command(text, ran, counted, searched):
	"""Delivers a typed command to command_controller, as the administrator."""
	admin = int(str(dcb.TELEGRAM_ADMIN).split(",")[0])
	message = MagicMock()
	message.text = text
	message.from_user.id = admin
	message.chat.id = admin
	message.chat.type = "private"
	message.chat.is_forum = False
	message.message_thread_id = None
	dcb.command_controller(message)


def test_a_typed_command_counts_only_names_the_bot_knows():
	"""
	The command was cut at the first space only, while telebot matches by any
	whitespace: "/logs", a newline and a container name reached the statistics
	as "cmd_logs\nnginx", name included, and matched no command so it did
	nothing either.
	"""
	ran, counted, searched = [], [], []
	original = (dict(dcb.COMMAND_ACTIONS), dcb.count_usage, dcb.resolve_container_argument,
				dcb.delete_message, dcb._bot_identity)
	for name in list(dcb.COMMAND_ACTIONS):
		dcb.COMMAND_ACTIONS[name] = (lambda n: lambda **kw: ran.append((n, kw.get("container_id"), kw.get("argument"))))(name)
	dcb.count_usage = counted.append
	dcb.resolve_container_argument = lambda argument: searched.append(argument) or ("h_local:abc12", "nginx", [])
	dcb.delete_message = lambda *a, **k: None
	dcb._bot_identity = MagicMock(username="ControllerBot", id=999)
	try:
		for text in ("/logs\nnginx", "/logs\tnginx", "/logs\u00a0nginx", "/logs nginx"):
			ran.clear(); counted.clear()
			_type_command(text, ran, counted, searched)
			assert counted == ["cmd_logs"], (text, counted)
			assert ran and ran[0][:2] == ("/logs", "h_local:abc12"), (text, ran)

		# Addressed to this bot, in any case: runs.
		ran.clear(); counted.clear()
		_type_command("/list@controllerbot", ran, counted, searched)
		assert [r[0] for r in ran] == ["/list"] and counted == ["cmd_list"], (ran, counted)

		# Addressed to another bot in the same group: not ours.
		ran.clear(); counted.clear()
		_type_command("/stop@OtroBot nginx", ran, counted, searched)
		assert ran == [] and counted == [], (ran, counted)

		# A command that takes no container does not search every host for one.
		searched.clear()
		for text in ("/list nginx", "/prune algo", "/updateall x", "/mute 10"):
			_type_command(text, ran, counted, searched)
		assert searched == [], searched
	finally:
		dcb.COMMAND_ACTIONS.clear(); dcb.COMMAND_ACTIONS.update(original[0])
		(_, dcb.count_usage, dcb.resolve_container_argument, dcb.delete_message, dcb._bot_identity) = original


def test_someone_who_is_not_an_administrator_learns_nothing_from_a_name():
	"""
	The container was looked up before checking who was asking, so anyone in
	the group typing a name two hosts share got the picker —hosts and all—
	posted for them.
	"""
	sent, searched = [], []
	original = (dcb.resolve_container_argument, dcb.send_container_disambiguation,
				dcb.send_message, dcb.is_admin, dcb._bot_identity, dcb.is_allowed_origin)
	dcb.resolve_container_argument = lambda argument: searched.append(argument) or (None, "plex", [1, 2])
	dcb.send_container_disambiguation = lambda *a, **k: sent.append("picker")
	dcb.send_message = lambda **kw: sent.append(kw.get("message"))
	dcb.is_admin = lambda user_id: False
	dcb.is_allowed_origin = lambda chat, user_id: True
	dcb._bot_identity = MagicMock(username="ControllerBot", id=999)
	try:
		message = MagicMock()
		message.text = "/stop plex"
		message.chat.type = "private"
		message.chat.is_forum = False
		message.message_thread_id = None
		dcb.command_controller(message)
		assert searched == [] and "picker" not in sent, (searched, sent)
	finally:
		(dcb.resolve_container_argument, dcb.send_container_disambiguation, dcb.send_message,
			dcb.is_admin, dcb._bot_identity, dcb.is_allowed_origin) = original


def test_a_mute_someone_asked_for_is_always_confirmed():
	"""
	Without extended messages /mute answered nothing, which reads as it not
	having worked. A scheduled mute, and the timer running out, stay quiet.
	"""
	sent = []
	original = (dcb.send_message, store.get("bot.extended_messages"))
	dcb.send_message = lambda **kw: sent.append(kw.get("message"))
	store.set("bot.extended_messages", False)
	try:
		commands.cmd_mute(argument="5")
		commands.cmd_mute(argument="0")
		assert sent[0].startswith(i18n.get_text("muted", "\0").split("\0")[0]) and sent[1:] == [i18n.get_text("unmuted")], sent
		sent.clear()
		dcb.mute(5)
		dcb.unmute()
		assert sent == [], sent
	finally:
		dcb.unmute()   # con el envío aún interceptado
		dcb.send_message = original[0]
		store.set("bot.extended_messages", original[1])


def test_every_command_survives_the_host_being_down():
	"""Same promise as the buttons: a machine that is gone degrades, not crashes."""
	import docker

	down = Exception("no route to host")

	def dead(*args, **kwargs):
		fake = MagicMock()
		for attribute in ("ping", "info", "version", "df"):
			getattr(fake, attribute).side_effect = down
		for collection in ("containers", "images", "volumes", "networks"):
			for method in ("list", "get", "prune"):
				getattr(getattr(fake, collection), method).side_effect = down
		return fake

	local = dcb.host_registry.local_host_id()
	undo, restore = _quiet_bot(), _snapshot_settings()
	original_sdk = docker.DockerClient
	docker.DockerClient = dead
	dcb.host_registry.reset(); dcb.forget_managers()
	try:
		broken = _press_every_command(container_id=f"{local}:abc12", container_name="nginx")
	finally:
		docker.DockerClient = original_sdk
		undo(); restore()
	assert not broken, "comandos que revientan con el host caído:\n" + "\n".join(
		f"  {name}: {type(e).__name__}: {e}" for name, e in broken)


def _press_every_callback():
	"""
	Runs every registered handler with a plausible context, and returns the
	ones that raised as (name, exception).

	Handlers are called directly rather than through the dispatcher: what is
	being exercised is the body of each one, which is where the code that
	nothing else in this file reaches actually lives.
	"""
	local = dcb.host_registry.local_host_id()
	reference = f"{local}:abc12"
	broken = []
	for name, spec in sorted(callback_registry.specs().items()):
		fields = {"call": MagicMock(id="q1"), "chatId": 1, "messageId": 2,
					"userId": 1, "comando": name, "multiAction": None,
					"hostId": local, "containerId": reference}
		for param in spec.params:
			if param == "value":
				value = _VALUE_FOR.get(name, "x")
				fields[param] = local if value == "host" else value
			elif param == "containerId":
				fields[param] = reference
			else:
				fields[param] = _ARG_FOR.get(param, "x")
		try:
			spec.handler(callback_registry.Context(**fields))
		except Exception as e:
			broken.append((name, e))
	return broken


def _quiet_bot():
	"""Silences everything that leaves the process, and returns the undo."""
	sent = MagicMock(message_id=1)
	sent.chat.id = 1
	names = ("send_message", "edit_message_text", "edit_message_text_sync", "send_document",
				"send_message_to_notification_channel")
	silent = ("delete_message", "edit_message_reply_markup",
				"edit_message_reply_markup_sync", "answer_callback_quietly")
	original = {n: getattr(dcb, n) for n in names + silent}
	original["requests"] = dcb.requests
	original["bot"] = dcb.bot
	for n in names:
		setattr(dcb, n, lambda *a, **k: sent)
	for n in silent:
		setattr(dcb, n, lambda *a, **k: None)
	dcb.requests = MagicMock()   # /donors and /changetag would hit the network
	dcb.bot = MagicMock()

	def undo():
		for n, value in original.items():
			setattr(dcb, n, value)
	return undo


def _snapshot_settings():
	"""Settings and hosts, so a handler that writes cannot leak into the next test."""
	import copy
	saved = (copy.deepcopy(store.get("bot")), copy.deepcopy(store.get("hosts")))

    # noqa: the closure is the point
	def restore():
		store.set("bot", saved[0])
		store.set("hosts", saved[1])
		dcb.host_registry.reset()
		dcb.forget_managers()
	return restore


def test_every_button_can_be_pressed():
	"""
	Not one of the 97 registered callbacks was reached by any test in this file
	before this one: the suite checked keyboards, locales, the store and the
	registry, and never actually pressed a button. Which is precisely where a
	name that does not exist, or an attribute read off None, waits.
	"""
	undo, restore = _quiet_bot(), _snapshot_settings()
	try:
		broken = _press_every_callback()
	finally:
		undo(); restore()
	assert not broken, "callbacks que revientan al pulsarlos:\n" + "\n".join(
		f"  {name}: {type(e).__name__}: {e}" for name, e in broken)


def test_every_button_survives_telegram_refusing_to_send():
	"""
	send_message returns None when the send fails, and that None then gets used
	as if it were a message. Three handlers shipped exactly that bug; this
	makes the whole set answer the question.
	"""
	undo, restore = _quiet_bot(), _snapshot_settings()
	for name in ("send_message", "edit_message_text", "send_document",
					"send_message_to_notification_channel"):
		setattr(dcb, name, lambda *a, **k: None)
	try:
		broken = _press_every_callback()
	finally:
		undo(); restore()
	assert not broken, "callbacks que revientan si el envío falla:\n" + "\n".join(
		f"  {name}: {type(e).__name__}: {e}" for name, e in broken)


def test_every_button_survives_the_host_being_down():
	"""
	The promise is that one machine being down degrades what it can and nothing
	else. It did not hold: with the daemon refusing every call, twenty-five
	callbacks raised instead of saying so, because the guards caught
	HostUnavailable — which is what *building* a client raises — and a dead
	host fails on the call after that.
	"""
	import docker

	down = Exception("no route to host")

	def dead(*args, **kwargs):
		fake = MagicMock()
		for attribute in ("ping", "info", "version", "df"):
			getattr(fake, attribute).side_effect = down
		for collection in ("containers", "images", "volumes", "networks"):
			for method in ("list", "get", "prune"):
				getattr(getattr(fake, collection), method).side_effect = down
		return fake

	undo, restore = _quiet_bot(), _snapshot_settings()
	original_sdk = docker.DockerClient
    # noqa
	docker.DockerClient = dead
	dcb.host_registry.reset(); dcb.forget_managers()
	try:
		broken = _press_every_callback()
	finally:
		docker.DockerClient = original_sdk
		undo(); restore()
	# Saying which host it is counts as an answer: the dispatcher tells it.
	broken = [(name, e) for name, e in broken if not isinstance(e, dcb.host_registry.HostUnavailable)]
	assert not broken, "callbacks que revientan con el host caído:\n" + "\n".join(
		f"  {name}: {type(e).__name__}: {e}" for name, e in broken)


def test_info_reads_the_update_cache_of_its_own_host():
	"""
	The same image and name on two machines have two independent answers. /info
	read the cache without saying which host it was asking about, so on a
	remote container it reported the local machine's: the update button
	appeared with nothing to update, and hid a real one.
	"""
	_with_hosts(HOST_FIXTURE, unreachable=())
	nginx = _container("nginx", "running", image="nginx:1.27")
	# Pending on the NAS, up to date locally.
	dcb.save_container_update_status("nginx:1.27", "nginx", True, "h_nas")
	dcb.save_container_update_status("nginx:1.27", "nginx", False, "h_local")

	original = dcb.DockerManager.list_containers
	original_get = dcb.DockerManager.container_named
	dcb.DockerManager.list_containers = lambda self, comando="": [nginx]
	dcb.DockerManager.container_named = lambda self, name: nginx
	captured = {}
	original_send = dcb.send_message
	dcb.send_message = lambda message="", reply_markup=None, **kw: captured.update(
		message=message, reply_markup=reply_markup) or None
	try:
		for host_id, expected in (("h_nas", True), ("h_local", False)):
			owner = dcb.manager(host_id)
			owner.client.containers.get = lambda _id, _c=nginx: _c
			_text, possible_update, _can_start, _updates = owner.get_info(container_id="abc12", container_name="nginx")
			assert possible_update is expected, (host_id, possible_update)
	finally:
		dcb.DockerManager.list_containers = original
		dcb.DockerManager.container_named = original_get
		dcb.send_message = original_send
		_restore_hosts()


def test_update_clears_the_update_cache_of_its_own_host():
	"""
	Updating a remote container cleared the local machine's cache entry instead
	of the remote one, so after the update the remote kept reporting an update
	available. The success write went through save_container_update_status
	without a host, which defaults to the local machine.
	"""
	_with_hosts(HOST_FIXTURE, unreachable=())
	try:
		dcb.save_container_update_status("nginx:1.27", "nginx", True, "h_nas")
		dcb.save_container_update_status("nginx:1.27", "nginx", True, "h_local")

		captured = {}
		original_perform = dcb.perform_update
		original_extract = dcb.extract_container_config
		dcb.perform_update = lambda **kwargs: captured.update(save=kwargs["save_status_func"],
															  remove=kwargs["remove_image_func"],
															  client=kwargs["client"],
															  container=kwargs["container"]) or "ok"
		dcb.extract_container_config = lambda container, tag=None: {"image": "nginx:1.27"}
		try:
			owner = dcb.manager("h_nas")
			owner.client.containers.get = lambda _id: _container("nginx", "running", image="nginx:1.27")
			owner.update(container_id="abc12", container_name="nginx", message=None, bot=None)
		finally:
			dcb.perform_update = original_perform
			dcb.extract_container_config = original_extract
		assert "save" in captured, "update did not reach perform_update"
		# Its steps go through the update client, the container included: one
		# that gave up after thirty seconds on a slow disk left it stopped.
		import host_registry
		slow = host_registry.update_client("h_nas")
		assert captured["client"] is slow and captured["client"] is not owner.client
		assert captured["container"] is slow.containers.get.return_value, "el contenedor sigue en el cliente normal"
		# perform_update reports success with (image, name, False).
		captured["save"]("nginx:1.27", "nginx", False)
		assert dcb.read_container_update_status("nginx:1.27", "nginx", "h_nas") is False
		assert dcb.read_container_update_status("nginx:1.27", "nginx", "h_local") is True
		# And the old image is deleted on that host too, once the update is over.
		handed = []
		original_delete = dcb.delete_old_images
		dcb.delete_old_images = handed.extend
		try:
			with dcb.old_images_deleted_afterwards():
				captured["remove"]("sha256:old")
				assert handed == [], "se borró la imagen antes de acabar"
		finally:
			dcb.delete_old_images = original_delete
		assert handed == [("h_nas", "sha256:old")], handed
	finally:
		store.forget_update_status("h_nas", "nginx")
		store.forget_update_status("h_local", "nginx")
		_restore_hosts()


def test_the_ports_screen_asks_about_the_host_you_are_looking_at():
	"""
	/ports lets you pick a host and lists that host's ports correctly. Its two
	buttons did not: generating a free port and checking one both answered
	about the machine the bot runs on, so on a remote host's screen the bot
	would hand you a port that is taken there and call it free. Wrong answers,
	not rough ones — the kind somebody deploys on top of.
	"""
	_with_hosts(HOST_FIXTURE, unreachable=())
	# 8080 taken on the NAS, nothing taken locally.
	occupied = _container("plex", "running")
	occupied.attrs = {"Config": {"Image": "plex:latest"},
						"HostConfig": {"NetworkMode": "bridge",
										"PortBindings": {"32400/tcp": [{"HostPort": "8080"}]}}}
	fake = {"h_local": [], "h_nas": [occupied]}
	original = dcb.DockerManager.list_containers
	dcb.DockerManager.list_containers = lambda self, comando="", inspect=False: fake[self.host_id]
	# The bind the bot does for its own machine, decided here: depending on
	# what happens to listen on the machine running the tests made this fail
	# wherever 8080 was in use.
	bind_free = {"value": True}
	dcb.port_manager._is_port_available = lambda port: bind_free["value"]
	try:
		taken_on_nas, _, _ = dcb.check_specific_port(8080, "h_nas")
		free_locally, _, _ = dcb.check_specific_port(8080, "h_local")
		assert taken_on_nas is False, "8080 está ocupado en el nas"
		assert free_locally is True, "y libre en el host local"

		# Something of the bot's own machine listening on a port says nothing
		# about another one: for the NAS, only what its containers publish.
		bind_free["value"] = False
		free_on_nas, _, _ = dcb.check_specific_port(9090, "h_nas")
		taken_locally, _, _ = dcb.check_specific_port(9090, "h_local")
		assert free_on_nas is True, "nada publica el 9090 en el nas"
		assert taken_locally is False, "pero aquí algo lo usa"

		# And the buttons carry the host, or the answer above cannot be asked.
		captured = {}
		original_send = dcb.send_message
		dcb.send_message = lambda message="", reply_markup=None, **kw: captured.update(
			reply_markup=reply_markup) or None
		try:
			dcb.show_container_ports("h_nas")
		finally:
			dcb.send_message = original_send
		callbacks_seen = harness.keyboard_callbacks(captured["reply_markup"])
		assert "generatePort|h_nas" in callbacks_seen, callbacks_seen
		assert "checkPort|h_nas" in callbacks_seen, callbacks_seen
	finally:
		dcb.DockerManager.list_containers = original
		del dcb.port_manager._is_port_available
		_restore_hosts()


def test_a_port_question_about_a_host_that_is_gone_says_so():
	"""
	A button lives on a message and the message outlives the host: pressing an
	old one after removing that machine used to raise. Later it said that no
	port was free, and named the host by its internal id.
	"""
	try:
		dcb.get_random_available_port("h_vanished")
		raise AssertionError("no hay host al que preguntar")
	except dcb.host_registry.HostUnavailable as e:
		message = dcb.host_unusable(e.host_id, e.reason)
	assert message == dcb.get_text("host_not_in_use", dcb.get_text("host_unknown"), dcb.get_text("host_removed")), message
	available, answer, _ = dcb.check_specific_port(8080, "h_vanished")
	assert available is False and answer == message, answer


def _capture_updateall():
	"""Runs /updateall and returns the message and keyboard it sent."""
	captured = {}
	original = (dcb.send_message, dcb.update_available,
				dcb.save_update_data, dcb.save_container_refs)
	dcb.send_message = lambda message="", reply_markup=None, **kwargs: captured.update(
		message=message, reply_markup=reply_markup) or None
	# The update cache is not what this is about: every container has one
	# pending, so the list is the whole fleet.
	dcb.update_available = lambda container, host_id=None: True
	dcb.save_update_data = lambda *a, **k: None
	dcb.save_container_refs = lambda *a, **k: None
	try:
		commands.cmd_updateall()
	finally:
		(dcb.send_message, dcb.update_available,
			dcb.save_update_data, dcb.save_container_refs) = original
	return captured.get("message", ""), captured.get("reply_markup")


def test_updateall_lists_every_host_and_its_buttons_carry_references():
	"""
	The manual command has to see what the automatic daemon sees. Listing only
	the local machine made the two disagree about what needs updating, and the
	bare ids its buttons carried resolved against the local host wherever the
	container actually lived.
	"""
	_with_hosts(HOST_FIXTURE, unreachable=())
	fake = {
		"h_local": [_container("nginx", "running")],
		"h_nas": [_container("plex", "running")],
	}
	original = dcb.DockerManager.list_containers
	dcb.DockerManager.list_containers = lambda self, comando="": fake[self.host_id]
	try:
		callbacks = harness.keyboard_callbacks(dcb.buttons.plain_markup(*_capture_updateall()))
		toggles = [c for c in callbacks if c.startswith("toggleUpdate|")]
		assert len(toggles) == 2, callbacks
		assert {dcb.ref_host(c.split("|", 1)[1]) for c in toggles} == {"h_local", "h_nas"}, toggles
		for callback in toggles:
			reference = callback.split("|", 1)[1]
			assert dcb.CONTAINER_REF_SEPARATOR in reference, reference
	finally:
		dcb.DockerManager.list_containers = original
		_restore_hosts()


def test_updateall_names_the_host_on_a_button_only_when_the_list_spans_hosts():
	"""
	Two machines can hold the same container name, so a fleet-wide list has to
	say which is which. On the first render as much as on the repaint after a
	tap: they go through the same builder for exactly that reason.
	"""
	_with_hosts(HOST_FIXTURE, unreachable=())
	fake = {
		"h_local": [_container("nginx", "running")],
		"h_nas": [_container("nginx", "running")],
	}
	original = dcb.DockerManager.list_containers
	dcb.DockerManager.list_containers = lambda self, comando="": fake[self.host_id]
	try:
		text, markup = _capture_updateall()
		assert text.index("casa") < text.index("toggleUpdate|h_local") < text.index("🖥️ <b>nas") < text.index("toggleUpdate|h_nas"), text
		# And on the button itself where it cannot be under its host.
		markup = dcb.buttons.plain_markup(text, markup)
		labels = harness.keyboard_labels(markup)
		assert any("casa" in label and "nginx" in label for label in labels), labels
		assert any("nas" in label and "nginx" in label for label in labels), labels

		# And the repaint agrees: the toggle rebuilds from the same pairs.
		pairs = [[c.split("|", 1)[1], "nginx"]
					for c in harness.keyboard_callbacks(markup) if c.startswith("toggleUpdate|")]
		repainted = harness.keyboard_labels(dcb.buttons.plain_markup(*dcb.update_list_screen(pairs, set())))
		assert any("casa" in label for label in repainted), repainted
		assert any("nas" in label for label in repainted), repainted
	finally:
		dcb.DockerManager.list_containers = original
		_restore_hosts()


def test_a_list_across_hosts_has_each_container_under_its_host_and_keeps_the_columns():
	"""
	All together, each button had to carry the name of its host, and two to a
	row did not fit on a phone: the columns chosen meant nothing there. Under
	its host a name is enough.
	"""
	_with_hosts(HOST_FIXTURE, unreachable=())
	previous = store.get("bot.button_columns")
	store.set("bot.button_columns", 2)
	try:
		pairs = [[dcb.make_ref("h_local", "aaaaa"), "nginx"], [dcb.make_ref("h_nas", "bbbbb"), "plex"],
					[dcb.make_ref("h_nas", "ccccc"), "sonarr"], [dcb.make_ref("h_nas", "ddddd"), "radarr"]]
		text, markup = dcb.update_list_screen(pairs, {pairs[1][0]})
		blocks = harness.Rich(dcb.buttons.rich_html(text, markup)).blocks
		shown = [[button["text"] for button in block["buttons"]] for block in blocks if block["type"] == "buttons"]
		assert shown[:3] == [["➕ nginx"], ["✅ plex", "➕ sonarr"], ["➕ radarr"]], shown
		assert [block["type"] for block in blocks][:3] == ["heading", "paragraph", "buttons"], blocks
		# Where there are no blocks they are all under the text, and say their host.
		plain = harness.keyboard_labels(dcb.buttons.plain_markup(text, markup))
		assert plain[:2] == ["casa · ➕ nginx", "nas · ✅ plex"], plain

		one_host = [[dcb.make_ref("h_local", c), n] for c, n in (("aaaaa", "nginx"), ("bbbbb", "plex"))]
		text, markup = dcb.update_list_screen(one_host, set())
		assert [len(row) for row in markup.keyboard[:-2]] == [2] and "<tg-button-row" not in text, text
	finally:
		store.set("bot.button_columns", previous)
		_restore_hosts()


def test_confirming_a_selection_across_hosts_names_each_host():
	"""The same name on two hosts is two different updates, and the confirmation has to show it."""
	_with_hosts(HOST_FIXTURE, unreachable=())
	sent = []
	originals = (dcb.load_update_data, dcb.send_message)
	local, nas = dcb.make_ref("h_local", "aaaaa"), dcb.make_ref("h_nas", "bbbbb")
	dcb.load_update_data = lambda chat_id, message_id: ([[local, "nginx"], [nas, "nginx"]], [local, nas])
	dcb.send_message = lambda message="", **kw: sent.append(message)
	try:
		dcb.confirm_update_selected(1, 2)
		assert f"🖥️ <b>casa</b>\n{_named('nginx')}" in sent[0], sent
		assert f"🖥️ <b>nas</b>\n{_named('nginx')}" in sent[0], sent
	finally:
		dcb.load_update_data, dcb.send_message = originals
		_restore_hosts()


def test_a_single_host_updateall_names_no_host():
	"""The golden rule: with one host the list reads as it always did."""
	_with_hosts([HOST_FIXTURE[0]], unreachable=())
	original = dcb.DockerManager.list_containers
	dcb.DockerManager.list_containers = lambda self, comando="": [_container("nginx", "running")]
	try:
		_text, markup = _capture_updateall()
		labels = [label for label in harness.keyboard_labels(markup) if "nginx" in label]
		assert labels, harness.keyboard_labels(markup)
		for label in labels:
			assert "casa" not in label and "\u00b7" not in label, label
	finally:
		dcb.DockerManager.list_containers = original
		_restore_hosts()


def test_container_buttons_carry_their_host():
	"""
	The whole point: a button has to say which machine it means, or five hex
	characters could match a container on the wrong one.
	"""
	_with_hosts(HOST_FIXTURE, unreachable=())
	original = dcb.DockerManager.list_containers
	dcb.DockerManager.list_containers = lambda self, comando="": (
		[_container("plex", "exited")] if self.host_id == "h_nas" else [])
	try:
		_, markup = _capture_picker("Run")
		for data in harness.keyboard_callbacks(markup):
			if data == "cerrar":
				continue
			assert data.startswith("run|h_nas:"), data
			assert len(data.encode()) <= 64
	finally:
		dcb.DockerManager.list_containers = original
		_restore_hosts()


def test_every_picker_action_has_its_texts():
	"""A missing key would show the raw key name to the user."""
	for action, spec in dcb.PICKER_ACTIONS.items():
		for locale in ("es", "en"):
			keys = i18n.load_locale(locale)
			assert spec["prompt_key"] in keys, (action, spec["prompt_key"], locale)
			assert spec["empty_key"] in keys, (action, spec["empty_key"], locale)


def test_an_unknown_picker_action_is_ignored():
	captured = {}
	original = dcb.edit_message_text
	dcb.edit_message_text = lambda *a, **kw: captured.update(called=True)
	try:
		dcb.render_picker_for_host(1, 2, "NoExiste", "h_local")
		assert not captured, "no debe repintar nada"
	finally:
		dcb.edit_message_text = original


# ---------------------------------------------------------------------------
# The session cache
# ---------------------------------------------------------------------------

def test_the_session_cache_is_json_and_keeps_its_sets():
	"""
	JSON and not pickle: the cache directory lives in the volume the user
	mounts, and unpickling is running whatever is in the file. Sets do not
	survive JSON on their own, and two entries here hold one.
	"""
	dcb.write_cache_item("probe_1", {"containers": [["a", "nginx"]], "selected": {"nginx"}})
	path = dcb._cache_path("probe_1")
	assert path.endswith(".json")
	json.loads(open(path, encoding="utf-8").read())   # legible sin ejecutar nada

	value = dcb.read_cache_item("probe_1")
	assert value["selected"] == {"nginx"}
	assert value["containers"] == [["a", "nginx"]]
	dcb.delete_cache_item("probe_1")
	assert dcb.read_cache_item("probe_1") is None


def test_a_cache_entry_nobody_touches_expires():
	"""
	Interface state for menus nobody is looking at any more, sitting in the one
	directory that survives every update.
	"""
	dcb.write_cache_item("probe_old", {"action": "Stop"})
	stale = time.time() - dcb.CACHE_TTL_SECONDS - 60
	os.utime(dcb._cache_path("probe_old"), (stale, stale))
	assert dcb.read_cache_item("probe_old") is None
	assert not os.path.exists(dcb._cache_path("probe_old"))


def test_reading_an_entry_pushes_its_expiry_back():
	"""A menu still in use must not stop working underneath someone."""
	dcb.write_cache_item("probe_used", {"action": "Stop"})
	nearly = time.time() - dcb.CACHE_TTL_SECONDS + 120
	os.utime(dcb._cache_path("probe_used"), (nearly, nearly))
	assert dcb.read_cache_item("probe_used") == {"action": "Stop"}
	assert time.time() - os.path.getmtime(dcb._cache_path("probe_used")) < 5
	dcb.delete_cache_item("probe_used")


def test_the_sweep_clears_stale_entries_and_old_pickles():
	"""
	Without a sweep the directory only ever grows, one file per menu opened.
	"""
	dcb.write_cache_item("probe_fresh", {"action": "Stop"})
	dcb.write_cache_item("probe_stale", {"action": "Stop"})
	stale = time.time() - dcb.CACHE_TTL_SECONDS - 60
	os.utime(dcb._cache_path("probe_stale"), (stale, stale))
	leftover = os.path.join(dcb._cache_dir(), "update_data_1_2")
	with open(leftover, "wb") as handle:
		handle.write(b"pickled junk")

	assert dcb.sweep_cache() >= 2
	assert not os.path.exists(leftover)
	assert dcb.read_cache_item("probe_stale") is None
	assert dcb.read_cache_item("probe_fresh") == {"action": "Stop"}
	dcb.delete_cache_item("probe_fresh")


# ---------------------------------------------------------------------------
# The multi-selection session
# ---------------------------------------------------------------------------

def test_the_session_remembers_its_host():
	"""
	Without it the repaint after every press rebuilt from the local host, so
	stopping a remote container swapped the list for the local machine's.
	"""
	dcb.save_multi_action(1, 2, "Stop", host_id="h_nas")
	session = dcb.load_multi_action(1, 2)
	assert session["host"] == "h_nas"
	dcb.clear_multi_action(1, 2)


def test_a_session_from_before_hosts_means_the_local_one():
	"""A menu left open across the upgrade still has to repaint."""
	dcb.write_cache_item("multi_action_1_2", {
		"_timestamp": __import__("datetime").datetime.now().isoformat(),
		"action": "Stop", "level": 1, "project": None, "done": set(),
	})
	session = dcb.load_multi_action(1, 2)
	assert session["host"] == dcb.host_registry.local_host_id()
	dcb.clear_multi_action(1, 2)


def test_repainting_rebuilds_from_the_session_host():
	"""
	The bug as reported: stop a container on Ganimedes and the refreshed menu
	showed the local containers instead.
	"""
	_with_hosts(HOST_FIXTURE, unreachable=())
	asked = []
	fake = {
		"h_local": [_container("nginx", "running")],
		"h_nas": [_container("plex", "running"), _container("tautulli", "running")],
	}
	original = dcb.DockerManager.list_containers

	def listing(self, comando=""):
		asked.append(self.host_id)
		return fake[self.host_id]

	dcb.DockerManager.list_containers = listing
	captured = {}
	original_edit = dcb.edit_message_text
	dcb.edit_message_text = lambda text, chat, message, **kw: captured.update(
		text=text, markup=kw.get("reply_markup"))
	try:
		dcb.save_multi_action(1, 2, "Stop", host_id="h_nas")
		asked.clear()
		dcb.refresh_multi_action_menu(1, 2, ["plex"], succeeded=True)

		assert asked == ["h_nas"], f"reconstruyó desde {asked}, no desde el host de la sesión"
		labels = harness.keyboard_labels(captured["markup"])
		assert any("tautulli" in l for l in labels), labels
		assert not any("nginx" in l for l in labels), f"salieron los del host local: {labels}"
		# Y uno que sigue en marcha tras pararlo no dice que está hecho.
		assert "🟢 plex" in labels, labels
	finally:
		dcb.DockerManager.list_containers = original
		dcb.edit_message_text = original_edit
		dcb.clear_multi_action(1, 2)
		_restore_hosts()


def test_the_containers_it_offers_keep_their_host():
	"""A repaint must not hand back buttons pointing at the wrong machine."""
	_with_hosts(HOST_FIXTURE, unreachable=())
	original = dcb.DockerManager.list_containers
	dcb.DockerManager.list_containers = lambda self, comando="": (
		[_container("plex", "running")] if self.host_id == "h_nas" else [_container("nginx", "running")])
	captured = {}
	original_edit = dcb.edit_message_text
	dcb.edit_message_text = lambda text, chat, message, **kw: captured.update(markup=kw.get("reply_markup"))
	try:
		dcb.save_multi_action(1, 2, "Stop", host_id="h_nas")
		dcb.refresh_multi_action_menu(1, 2, None)
		for data in harness.keyboard_callbacks(captured["markup"]):
			if data == "cerrar":
				continue
			assert dcb.ref_host(data.split("|", 1)[1]) == "h_nas", data
	finally:
		dcb.DockerManager.list_containers = original
		dcb.edit_message_text = original_edit
		dcb.clear_multi_action(1, 2)
		_restore_hosts()


# ---------------------------------------------------------------------------
# Resolving a typed container name
# ---------------------------------------------------------------------------

def test_a_name_is_searched_on_every_host():
	"""
	What keeps a single-host bot feeling unchanged while a multi-host one needs
	no extra typing.
	"""
	_with_hosts(HOST_FIXTURE, unreachable=())
	original = dcb.DockerManager.list_containers
	dcb.DockerManager.list_containers = lambda self, comando="": (
		[_container("plex", "running")] if self.host_id == "h_nas" else [_container("nginx", "running")])
	try:
		ref, name, candidates = dcb.resolve_container_argument("plex")
		assert candidates == []
		assert dcb.ref_host(ref) == "h_nas", ref
		assert name == "plex"

		ref, name, candidates = dcb.resolve_container_argument("nginx")
		assert dcb.ref_host(ref) == "h_local", ref
	finally:
		dcb.DockerManager.list_containers = original
		_restore_hosts()


def test_a_repeated_name_asks_instead_of_guessing():
	"""
	Guessing here would act on the wrong machine silently, which for /stop or
	/delete is not recoverable.
	"""
	_with_hosts(HOST_FIXTURE, unreachable=())
	original = dcb.DockerManager.list_containers
	dcb.DockerManager.list_containers = lambda self, comando="": [_container("plex", "running")]
	try:
		ref, name, candidates = dcb.resolve_container_argument("plex")
		assert ref is None, "no debe elegir por su cuenta"
		assert name == "plex"
		assert {entry["id"] for entry, _ in candidates} == {"h_local", "h_nas"}
	finally:
		dcb.DockerManager.list_containers = original
		_restore_hosts()


def test_the_host_prefix_shortcut():
	_with_hosts(HOST_FIXTURE, unreachable=())
	original = dcb.DockerManager.list_containers
	dcb.DockerManager.list_containers = lambda self, comando="": [_container("plex", "running")]
	try:
		ref, name, candidates = dcb.resolve_container_argument("nas:plex")
		assert candidates == []
		assert dcb.ref_host(ref) == "h_nas", ref
		assert name == "plex"

		# An unknown prefix is part of the name, not a host.
		ref, name, candidates = dcb.resolve_container_argument("noexiste:plex")
		assert (ref, name, candidates) == (None, "noexiste:plex", [])
	finally:
		dcb.DockerManager.list_containers = original
		_restore_hosts()


def test_an_unknown_name_resolves_to_nothing():
	_with_hosts(HOST_FIXTURE, unreachable=())
	original = dcb.DockerManager.list_containers
	dcb.DockerManager.list_containers = lambda self, comando="": [_container("nginx", "running")]
	try:
		assert dcb.resolve_container_argument("noexiste") == (None, "noexiste", [])
		assert dcb.resolve_container_argument("") == (None, None, [])
	finally:
		dcb.DockerManager.list_containers = original
		_restore_hosts()


def test_the_disambiguation_buttons_are_the_ordinary_ones():
	"""
	So choosing a host goes through exactly the same path as picking the
	container from a menu, with no second code path to keep in step.
	"""
	_with_hosts(HOST_FIXTURE, unreachable=())
	original = dcb.DockerManager.list_containers
	dcb.DockerManager.list_containers = lambda self, comando="": [_container("plex", "running")]
	captured = {}

	class Sent:
		chat = type("Chat", (), {"id": 1})()
		message_id = 2

	original_send = dcb.send_message
	dcb.send_message = lambda **kwargs: (captured.update(kwargs), Sent())[1]
	try:
		_, _, candidates = dcb.resolve_container_argument("plex")
		dcb.send_container_disambiguation("Stop", "plex", candidates)
		callbacks = harness.keyboard_callbacks(captured["reply_markup"])
		assert any(c.startswith("stop|h_local:") for c in callbacks), callbacks
		assert any(c.startswith("stop|h_nas:") for c in callbacks), callbacks
		for data in callbacks:
			if data != "cerrar":
				callback_registry.parse(data)
	finally:
		dcb.send_message = original_send
		dcb.DockerManager.list_containers = original
		_restore_hosts()


def test_every_command_with_a_picker_can_disambiguate():
	"""A command that can take a name must know which button to offer."""
	for command, action in dcb.COMMAND_PICKERS.items():
		spec = dcb.PICKER_ACTIONS.get(action)
		assert spec is not None, command
		assert spec.get("container_callback"), (command, action)
		assert callback_registry.get(spec["container_callback"]) is not None, spec


def test_a_host_screen_asks_only_for_the_host():
	"""
	It used to borrow the action's own prompt, so /prune asked for an object
	type and for a host in the same message, and /stop said "press a project
	or container" above a list of hosts.
	"""
	for action in list(dcb.PICKER_ACTIONS) + ["prune", "ports"]:
		text = dcb.host_question(action)
		assert dcb.get_text("pick_a_host") in text, (action, text)
		assert " - " not in text, f"{action}: el separador de botón se cuela en el título"
		assert len(text.strip().split("\n")) <= 3, (action, text)

	# And no instruction from the screen that comes after.
	stop = dcb.host_question("Stop")
	assert dcb.get_text("stop_a_container") not in stop, stop
	prune = dcb.host_question("prune")
	assert dcb.get_text("prune_system") not in prune, prune


def test_every_host_screen_has_its_title():
	"""A missing key would show the raw key name where the action should be."""
	for action in list(dcb.PICKER_ACTIONS) + ["prune", "ports"]:
		for locale in ("es", "en"):
			assert f"start_cmd_{action.lower()}" in i18n.load_locale(locale), (action, locale)


def test_prune_asks_which_host_when_there_are_several():
	"""It deletes things, so knowing where is worth a tap."""
	_with_hosts(HOST_FIXTURE, unreachable=())
	captured = {}
	original = dcb.send_message
	dcb.send_message = lambda **kwargs: captured.update(kwargs)
	try:
		dcb.send_prune_menu()
		callbacks = harness.keyboard_callbacks(captured["reply_markup"])
		assert "pruneHost|h_local" in callbacks, callbacks
		assert "pruneHost|h_nas" in callbacks, callbacks

		# With one host it goes straight to the object types, as it always did.
		captured.clear()
		_with_hosts([HOST_FIXTURE[0]], unreachable=())
		dcb.send_prune_menu()
		callbacks = harness.keyboard_callbacks(captured["reply_markup"])
		assert all(c.startswith("prune|") or c == "cerrar" for c in callbacks), callbacks
	finally:
		dcb.send_message = original
		_restore_hosts()


def test_the_prune_confirmation_names_the_host():
	_with_hosts(HOST_FIXTURE, unreachable=())
	captured = {}
	original = dcb.send_message
	dcb.send_message = lambda **kwargs: captured.update(kwargs)
	try:
		dcb.confirm_prune("Images", "h_nas")
		assert "nas" in captured["message"], captured["message"]
		assert "prune|pruneImages|h_nas" in harness.keyboard_callbacks(captured["reply_markup"])
	finally:
		dcb.send_message = original
		_restore_hosts()


# ---------------------------------------------------------------------------
# Whole-project actions and scheduling across hosts
# ---------------------------------------------------------------------------

def test_a_project_action_runs_on_the_project_host():
	"""
	A project name is no more unique between machines than a container name,
	so acting on one without saying where could restart the wrong stack.
	"""
	_with_hosts(HOST_FIXTURE, unreachable=())
	asked = []
	original = dcb.DockerManager.get_project_info
	dcb.DockerManager.get_project_info = lambda self, name: asked.append(self.host_id)
	original_send = dcb.send_message
	dcb.send_message = lambda *a, **kw: None
	try:
		dcb.run_compose_project("media", "h_nas")
		assert asked == ["h_nas"], asked
		asked.clear()
		dcb.delete_compose_project("media", "h_nas")
		assert asked == ["h_nas"], asked
	finally:
		dcb.DockerManager.get_project_info = original
		dcb.send_message = original_send
		_restore_hosts()


def test_a_project_action_paints_its_result_on_its_progress_line():
	"""
	The "Stopping project…" line was left behind for good, so the chat kept a
	promise of work under the message saying it was already done. It becomes
	that message.
	"""
	_with_hosts(HOST_FIXTURE, unreachable=())
	project = types.SimpleNamespace(containers=[])
	original_info = dcb.DockerManager.get_project_info
	dcb.DockerManager.get_project_info = lambda self, name: project
	original_send, original_delete = dcb.send_message, dcb.delete_message
	sent, deleted = [], []
	calls, add_message = _queue_recorder()
	original_add = dcb.message_queue.add_message
	dcb.message_queue.add_message = add_message
	def fake_send(**kw):
		sent.append(kw["message"])
		return types.SimpleNamespace(message_id=len(sent), chat=types.SimpleNamespace(id=5))
	dcb.send_message = fake_send
	dcb.delete_message = lambda message_id, *a, **kw: deleted.append(message_id)
	try:
		for action in (dcb.stop_compose_project, dcb.run_compose_project, dcb.restart_compose_project,
					   dcb.delete_compose_project):
			sent.clear(); deleted.clear(); calls.clear()
			action("media", "h_nas")
			assert not deleted and len(sent) == 1, (action.__name__, sent, deleted)
			assert [(name, args[:2]) for name, args in calls] == [("_edit_message_text_direct", (5, 1))], calls
	finally:
		dcb.message_queue.add_message = original_add
		dcb.DockerManager.get_project_info = original_info
		dcb.send_message, dcb.delete_message = original_send, original_delete
		_restore_hosts()


def test_a_host_that_hangs_does_not_hold_the_others():
	"""
	manager() built the client with the lock every host shares held. Over ssh a
	machine that drops off without closing the connection hangs that build, so
	one press on it stalled every other host's menu until the sweeps gave up
	on them and marked them down as well.
	"""
	import host_registry
	_with_hosts(HOST_FIXTURE, unreachable=())
	dcb.forget_managers()
	release = threading.Event()
	entered = threading.Event()
	original = host_registry.client

	def client(host_id):
		if host_id == "h_nas":
			entered.set()
			release.wait(10)
		return original(host_id)

	host_registry.client = client
	try:
		hanging = threading.Thread(target=lambda: dcb.manager("h_nas"), daemon=True)
		hanging.start()
		assert entered.wait(5)
		started = time.monotonic()
		local = dcb.manager("h_local")
		assert time.monotonic() - started < 2, "el host local ha esperado al colgado"
		assert local.host_id == "h_local"
	finally:
		release.set()
		hanging.join(5)
		host_registry.client = original
		dcb.forget_managers()
		_restore_hosts()


def test_two_listings_at_once_both_see_a_healthy_host():
	"""Same as the probe: a listing already running is shared, not a reason to leave the host out."""
	import host_registry
	_with_hosts(HOST_FIXTURE, unreachable=())
	original = dcb.DockerManager.list_containers

	def slow(self, comando=""):
		time.sleep(0.5)
		return [_container("plex" if self.host_id == "h_nas" else "nginx", "running")]

	dcb.DockerManager.list_containers = slow
	results = []
	try:
		sweeps = [threading.Thread(target=lambda: results.append(
			{entry["id"] for entry, _, _ in dcb.hosts_with_containers()})) for _ in range(2)]
		for sweep in sweeps:
			sweep.start()
			time.sleep(0.1)
		for sweep in sweeps:
			sweep.join(10)
		assert results == [{"h_local", "h_nas"}] * 2, results
	finally:
		dcb.DockerManager.list_containers = original
		_restore_hosts()


def test_ssh_hosts_are_bounded_in_every_image():
	"""docker-py reads the ssh pipe with no timeout; ssh's own keepalive is the only bound."""
	for name in ("Dockerfile", "dev/Dockerfile_local"):
		with open(os.path.join(harness.REPO, name), encoding="utf-8") as f:
			text = f.read()
		for option in ("BatchMode yes", "ConnectTimeout", "ServerAliveInterval", "ServerAliveCountMax"):
			assert option in text, f"{name} no fija {option}"


def test_a_typed_name_is_searched_with_the_menus_deadline():
	"""
	A typed "/stop plex" asked each host in turn with no bound, so one machine
	hanging held the command for as long as it liked. It goes through the
	parallel sweep the menus use, which gives up on a host at its deadline.
	"""
	_with_hosts(HOST_FIXTURE, unreachable=())
	original = (dcb.DockerManager.list_containers, dcb.disconnect_host)
	release = threading.Event()

	def listing(self, comando=""):
		if self.host_id == "h_nas":
			release.wait(10)
			return [_container("plex", "running")]
		return [_container("plex", "running"), _container("nginx", "running")]

	dcb.DockerManager.list_containers = listing
	dcb.disconnect_host = lambda host_id: None
	original_sweep = dcb.hosts_with_containers
	dcb.hosts_with_containers = lambda comando="": original_sweep(comando, list_deadline_seconds=1)
	try:
		started = time.monotonic()
		found = dcb.find_containers_by_name("plex")
		assert time.monotonic() - started < 5, "ha esperado al host colgado"
		assert [entry["id"] for entry, _ in found] == ["h_local"], found
	finally:
		release.set()
		dcb.hosts_with_containers = original_sweep
		dcb.DockerManager.list_containers, dcb.disconnect_host = original
		_restore_hosts()


def test_back_from_a_project_returns_to_the_host_it_came_from():
	"""
	"Back" carries no reference, so the dispatcher left the press on the local
	host and that won over everything: a remote project's Back showed the local
	list, and Cancel on deleting a remote project landed on the local delete
	menu. The message's own cache says which host it was showing.
	"""
	_with_hosts(HOST_FIXTURE, unreachable=())
	asked = []
	original_build = dcb.build_back_to_level1_keyboard
	dcb.build_back_to_level1_keyboard = lambda action, chat, msg, **kw: asked.append((action, kw.get("host_id")))
	chat, message = 501, 9001
	try:
		dcb.save_container_cache(chat, message, [_container("plex", "running")], "h_nas")
		base = {"call": MagicMock(id="q1"), "chatId": chat, "messageId": message, "userId": 1,
				"multiAction": None, "hostId": "h_local", "containerId": None}
		names = [f"backTo{a}Level1" for a in callbacks.PROJECT_NAVIGATION_ACTIONS]
		for name in names:
			spec = callback_registry.specs()[name]
			spec.handler(callback_registry.Context(comando=name, **base))
		wrong = [(action, host) for action, host in asked if host != "h_nas"]
		assert len(asked) == len(names) and not wrong, wrong or asked

		# A multi-selection session is the message's record too, and it wins
		# over the dispatcher's default.
		asked.clear()
		dcb.clear_container_cache(chat, message)
		dcb.save_multi_action(chat, message, "Stop", 2, "media", set(), "h_nas")
		dcb.back_to_level1_multi_aware("Stop", chat, message, "h_local")
		assert asked == [("Stop", "h_nas")], asked
	finally:
		dcb.build_back_to_level1_keyboard = original_build
		dcb.clear_container_cache(chat, message)
		dcb.clear_multi_action(chat, message)
		_restore_hosts()


def test_a_message_cached_before_the_host_was_stored_still_says_it():
	"""Menus already open when the bot is upgraded keep only references."""
	dcb.write_cache_item("containers_1_2", {"containers": {"h_nas:abc12": "plex"}})
	try:
		assert dcb.message_host(1, 2) == "h_nas"
		assert dcb.message_host(1, 3) is None
	finally:
		dcb.clear_container_cache(1, 2)


def _assert_telegram_html(text, where=""):
	"""
	Fails unless Telegram would parse `text`: only the tags it knows, balanced.

	What it does with anything else is refuse the whole message, so a stray
	`<` typed by the user is not a cosmetic problem but a screen that never
	arrives.
	"""
	from html.parser import HTMLParser

	# As the blocks of a rich message, when it has any, and as a plain one,
	# which is how it goes where those are refused.
	if dcb.buttons.needs_rich(text):
		harness.Rich(dcb.buttons.rich_html(text))
	text = dcb.buttons.plain_html(text)

	allowed = {"b", "strong", "i", "em", "u", "ins", "s", "strike", "del", "code", "pre", "a",
				"tg-spoiler", "tg-time", "span", "blockquote"}
	stack = []

	class Checker(HTMLParser):
		def handle_starttag(self, tag, attrs):
			assert tag in allowed, f"{where}: etiqueta <{tag}> en {text!r}"
			stack.append(tag)

		def handle_endtag(self, tag):
			assert stack and stack[-1] == tag, f"{where}: </{tag}> sin abrir en {text!r}"
			stack.pop()

	Checker(convert_charrefs=True).feed(text)
	assert not stack, f"{where}: sin cerrar {stack} en {text!r}"
	# The parser above reads `a < b` as text, and Telegram does not: any `<`
	# that does not open one of its tags makes it refuse the message.
	import re
	stray = re.sub(r"</?(?:%s)(?:\s[^>]*)?>" % "|".join(sorted(allowed, key=len, reverse=True)), "", text)
	assert "<" not in stray, f"{where}: «<» sin escapar en {text!r}"


def test_the_registry_of_an_image_is_read_the_way_docker_reads_it():
	"""`docker.io/library/nginx` is Docker Hub's nginx, not a repository by that name."""
	cases = {
		"nginx": (None, "nginx"),
		"linuxserver/plex": (None, "linuxserver/plex"),
		"docker.io/library/nginx": (None, "library/nginx"),
		"index.docker.io/linuxserver/plex": (None, "linuxserver/plex"),
		"lscr.io/linuxserver/plex": (None, "linuxserver/plex"),
		"ghcr.io/home-assistant/home-assistant": ("ghcr.io", "home-assistant/home-assistant"),
		"quay.io/prometheus/node-exporter": ("quay.io", "prometheus/node-exporter"),
		"nas:5000/app": ("nas:5000", "app"),
		"localhost/app": ("localhost", "app"),
	}
	for reference, expected in cases.items():
		assert dcb.split_registry(reference) == expected, (reference, dcb.split_registry(reference))


def test_the_more_info_link_points_somewhere_that_exists():
	cases = {
		"nginx:latest": "https://hub.docker.com/_/nginx",
		"docker.io/library/nginx:1.27": "https://hub.docker.com/_/nginx",
		"linuxserver/plex": "https://hub.docker.com/r/linuxserver/plex",
		"docker.io/linuxserver/plex:latest": "https://hub.docker.com/r/linuxserver/plex",
		"lscr.io/linuxserver/plex:latest": "https://hub.docker.com/r/linuxserver/plex",
		"quay.io/prometheus/node-exporter:v1": "https://quay.io/repository/prometheus/node-exporter",
		"ghcr.io/home-assistant/home-assistant:stable": "https://github.com/home-assistant/home-assistant/pkgs/container/home-assistant",
		# The package is all that follows the owner: with only its first part, GitHub answers 404.
		"ghcr.io/open-telemetry/opentelemetry-collector-releases/opentelemetry-collector:1":
			"https://github.com/open-telemetry/opentelemetry-collector-releases/pkgs/container/opentelemetry-collector-releases%2Fopentelemetry-collector",
		"gcr.io/cadvisor/cadvisor:v0.49": "https://gcr.io/cadvisor/cadvisor",
		"public.ecr.aws/docker/library:1": "https://gallery.ecr.aws/docker/library",
		"registro.example.com/app": None,
		"nas:5000/app:latest": None,
		"localhost/app": None,
	}
	for image, expected in cases.items():
		assert dcb.build_registry_url(image)[0] == expected, (image, dcb.build_registry_url(image))


def test_the_tags_of_docker_hub_are_the_ones_for_this_machine():
	"""A tag whose images are gone has none, and not an empty list: it took the whole list with it."""
	asked = []
	class Answer:
		status_code = 200
		def __init__(self, results):
			self.results = results
		def json(self):
			return {"results": self.results}
	tags = [{"name": "1.0", "images": [{"architecture": "amd64"}, {"architecture": "arm64"}]}, {"name": "0.9", "images": None},
			{"name": "0.8", "images": [{"architecture": "amd64"}]}, {"name": "0.7", "images": [{}]}]
	original = dcb.requests.get, dcb.get_my_architecture
	dcb.get_my_architecture = lambda host_id=None: "arm64"
	try:
		dcb.requests.get = lambda url, timeout: asked.append(url) or Answer(tags)
		assert dcb.get_docker_tags_from_DockerHub("nginx") == ["1.0"]
		assert dcb.get_docker_tags_from_DockerHub("linuxserver/plex") == ["1.0"]
		assert "/library/nginx/" in asked[0] and "/linuxserver/plex/" in asked[1], asked
		# None for it: all of them, which is better than saying there are none.
		dcb.requests.get = lambda url, timeout: Answer(tags[1:])
		assert dcb.get_docker_tags_from_DockerHub("nginx") == ["0.9", "0.8", "0.7"]
		dcb.get_my_architecture = lambda host_id=None: None
		assert dcb.get_docker_tags_from_DockerHub("nginx") == []
	finally:
		dcb.requests.get, dcb.get_my_architecture = original


def test_a_command_runs_without_a_shell_when_the_image_has_none():
	"""The daemon's own refusal of the shell, and not a command that says something like it, which had been run already."""
	refused = lambda shell: MagicMock(exit_code=127, output=f'OCI runtime exec failed: exec: "{shell}": executable file not found in $PATH'.encode())
	ran = []
	def exec_run(command):
		ran.append(command)
		return refused(command[0]) if command[0] in without else MagicMock(exit_code=0, output=b"hecho")
	container = MagicMock(exec_run=exec_run)
	owner = dcb.local_manager()
	original, owner.client.containers.get = owner.client.containers.get, lambda container_id: container
	try:
		for without, last in ((("sh", "bash"), ["ver", "--todo", "a b"]), (("sh",), ["bash", "-c", "ver --todo 'a b'"]), ((), ["sh", "-c", "ver --todo 'a b'"])):
			ran.clear()
			assert owner.execute_command("abc12", "web", "ver --todo 'a b'") == ("hecho", 0) and ran[-1] == last, ran
		# What the command itself prints is not a missing shell: once is enough.
		without = ()
		ran.clear()
		container.exec_run = lambda command: ran.append(command) or MagicMock(exit_code=127, output=b'"sh": no se pudo arrancar el servicio')
		assert owner.execute_command("abc12", "web", "desplegar")[1] == 127 and len(ran) == 1, ran
	finally:
		owner.client.containers.get = original


def test_a_mute_goes_on_after_a_restart_for_what_is_left_of_it():
	original = dcb._unmute_timer, dcb.unmute
	ended = []
	dcb.unmute = lambda: ended.append(True)
	try:
		dcb._unmute_timer = None
		store.state_set("mute_until", time.time() + 120)
		dcb.check_mute()
		assert dcb._unmute_timer is not None and 100 < dcb._unmute_timer.interval <= 120 and dcb.is_muted() and not ended
		dcb._unmute_timer.cancel()
		# Over while the bot was not running.
		store.state_set("mute_until", time.time() - 5)
		dcb.check_mute()
		assert ended == [True]
	finally:
		dcb._unmute_timer, dcb.unmute = original
		store.state_set("mute_until", 0)


def test_versions_read_old_to_new_and_escape_what_the_image_wrote():
	assert formatting.format_versions("1.43.3", "1.43.4") == "1.43.3 → <b>1.43.4</b>"
	# A rebuild of the same version, or one side unknown: what is known.
	assert formatting.format_versions("1.31.6", "1.31.6") == "1.31.6"
	assert formatting.format_versions("5.0.0_RC7", None) == "5.0.0_RC7"
	assert formatting.format_versions(None, None) == "" and formatting.version_lines(None, None) == ""
	assert "&lt;b&gt;" in formatting.format_versions("<b>", "2"), "una etiqueta es texto de la imagen"


def _comparison(old, new):
	return {'current_tag': 'plex:latest', 'new_tag': 'plex:latest', 'current_digest': 'aaa', 'new_digest': 'bbb',
			'current_size': '405MiB', 'new_size': '398MiB', 'size_diff': '-6.6MiB',
			'current_date': '2026-09-28', 'new_date': '2026-10-05', 'days_diff': 7,
			'description': None, 'registry_url': None, 'registry_name': None,
			'current_version': old, 'new_version': new, 'release_notes_url': None}


def test_the_comparison_says_what_decides_an_update_in_a_few_lines():
	"""
	It used to give both images' tags, dates, sizes and digests and the
	project's description, a screen long. Now: the versions, how old the new
	image is and its size change on one line; the major version warning; links.
	"""
	ref = dcb.make_ref("h_local", "abcde")
	t = i18n.get_text
	short = dcb.comparison_message(ref, "plex", dict(_comparison("1.43.3", "1.43.4"), new_age_days=2, size_delta=-6900000))
	assert short.endswith("</h2>\n" + formatting.table([
		(t("update_version"), "1.43.3 → <b>1.43.4</b>"), (t("update_published"), t("update_age_days", "2")), (t("info_size"), "-6.6MiB")])), short
	assert "aaa" not in short and "405MiB" not in short, "ni digest ni tamaños de cada imagen"

	long = dcb.comparison_message(ref, "plex", dict(_comparison("1.43.4.10903-e5521bd8c-ls326", "1.43.4.10903-e5521bd8c-ls327"),
														new_age_days=0))
	assert ("<td>1.43.4.10903-e5521bd8c-ls326<br>↓<br><b>1.43.4.10903-e5521bd8c-ls327</b></td>") in long, long

	# Without versions, `latest → latest` says nothing: only how old it is.
	bare = dcb.comparison_message(ref, "plex", dict(_comparison(None, None), new_age_days=1))
	assert bare.endswith("</h2>\n" + formatting.table([(t("update_published"), t("update_age_yesterday"))])), bare
	# Counted from the date of the image, when it is known.
	dated = dcb.comparison_message(ref, "plex", dict(_comparison(None, None), new_age_days=1, new_created_at=1766620800.5))
	assert '<tg-time unix="1766620800" format="r">' + t("update_age_yesterday") in dated, dated
	# A tag change without versions names the tags.
	tags = dcb.comparison_message(ref, "plex", dict(_comparison(None, None), new_tag="plex:beta"))
	assert "plex:latest → <b>plex:beta</b>" in tags, tags

	major = dcb.comparison_message(ref, "app", dict(_comparison("1.4.2", "2.0.0"), registry_url="https://hub.docker.com/r/a/b",
												registry_name="Docker Hub", release_notes_url="https://github.com/a/b/releases/tag/2.0.0"))
	assert t("update_major_short") in major, major
	assert major.endswith(f">{t('info_release_notes')}</a> · 🔗 <a href=\"https://hub.docker.com/r/a/b\">Docker Hub</a>"), major

	same = dcb.comparison_message(ref, "plex", dict(_comparison(None, None), new_digest="aaa", new_tag="plex:1"))
	assert same.endswith(t("update_same_image")), same
	for text in (short, long, bare, tags, major, same):
		_assert_telegram_html(text, "comparativa")


def test_the_update_list_offers_to_update_everything_in_one_tap():
	"""Marking all stays, and becomes "update selected (n)" once something is ticked."""
	pairs = [[dcb.make_ref("h_local", c), n] for c, n in (("aaaaa", "nginx"), ("bbbbb", "plex"))]
	t = i18n.get_text
	rows = dcb.build_generic_keyboard(pairs, set(), 7, "Update").keyboard
	assert [(b.text, b.callback_data) for b in rows[-2]] == [(t("button_mark_all"), "toggleUpdateAll")]
	assert [(b.text, b.callback_data) for b in rows[-1]] == [(t("button_update_all"), "updateEverything|7"),
																(t("button_close"), "cerrar")]
	rows = dcb.build_generic_keyboard(pairs, {pairs[0][0]}, 7, "Update").keyboard
	assert [(b.text, b.callback_data) for b in rows[-2]] == [(t("button_update_selected", 1), f"updateTicked|{dcb.ticked_code({pairs[0][0]})}")]
	assert rows[-1][0].callback_data == "updateEverything|7"

	confirmed = []
	original = (dcb.confirm_update_selected, dcb.send_message)
	dcb.confirm_update_selected = lambda chat, message: confirmed.append(dcb.load_update_data(chat, message))
	sent = []
	dcb.send_message = lambda **kw: sent.append(kw.get("message"))
	try:
		dcb.save_update_data(9, 90, pairs, {pairs[1][0]})
		callbacks.cb_updateEverything(_update_ctx("updateEverything", 9, 90, originalMessageId="90"))
		assert confirmed and confirmed[0][1] == {pairs[0][0], pairs[1][0]}, confirmed
		dcb.clear_update_data(9, 90)
		callbacks.cb_updateEverything(_update_ctx("updateEverything", 9, 90, originalMessageId="90"))
		assert sent == [t("update_list_expired")] and len(confirmed) == 1, sent
	finally:
		dcb.confirm_update_selected, dcb.send_message = original


def test_updating_one_by_hand_offers_to_let_it_update_on_its_own():
	"""Only for one container, by hand, with the check on, and nothing decided yet."""
	ref = dcb.make_ref("h_local", "aaaaa")
	plex = _container("plex", "running")
	plex.labels = {}
	plex.attrs = {"Config": {"Image": "plex:latest"}}
	owner = MagicMock(host_id="h_local")
	original = (dcb.find_live_container, dcb.might_be_the_bot, store.container_update_mode)
	dcb.find_live_container = lambda r, n: (owner, plex)
	dcb.might_be_the_bot = lambda h, i: False
	modes = {}
	store.container_update_mode = lambda h, n: modes.get(n)
	previous = store.get("bot.check_updates")
	try:
		store.set("bot.check_updates", True)
		offer = dcb.auto_update_offer(ref, "plex")
		assert offer.keyboard[0][0].callback_data.startswith("autoUpdateOffer|"), offer
		modes["plex"] = "auto"
		assert dcb.auto_update_offer(ref, "plex") is None
		modes.clear()
		plex.labels = {dcb.LABEL_AUTO_UPDATE: "false"}
		assert dcb.auto_update_offer(ref, "plex") is None, "una etiqueta decide"
		plex.labels = {}
		dcb.might_be_the_bot = lambda h, i: True
		assert dcb.auto_update_offer(ref, "plex") is None
		dcb.might_be_the_bot = lambda h, i: False
		store.set("bot.check_updates", False)
		assert dcb.auto_update_offer(ref, "plex") is None, "sin comprobación nada lo actualizaría"
	finally:
		store.set("bot.check_updates", previous)
		dcb.find_live_container, dcb.might_be_the_bot, store.container_update_mode = original


def test_the_offer_goes_under_one_update_by_hand_only():
	ref = dcb.make_ref("h_local", "aaaaa")
	sent, offers = [], []
	original = (dcb.send_message, dcb.perform_container_update, dcb.auto_update_offer, dcb.runs_latest_image,
				dcb.delete_message, dcb.update_result_text)
	dcb.send_message = lambda **kw: sent.append((kw.get("message"), kw.get("reply_markup"))) or MagicMock()
	dcb.perform_container_update = lambda *a, **kw: dcb.UpdateOutcome(True, "", "1", "2")
	dcb.auto_update_offer = lambda r, n: offers.append(n) or "MARKUP"
	dcb.runs_latest_image = lambda r, n: False
	dcb.delete_message = lambda *a, **kw: None
	dcb.update_result_text = lambda *a, **kw: "ok"
	previous = store.get("bot.extended_messages")
	try:
		store.set("bot.extended_messages", False)
		dcb.update_container(ref, "plex")
		assert sent[-1] == ("ok", "MARKUP"), sent
		sent.clear(); offers.clear()
		dcb.update_container(ref, "plex", tag="beta")
		assert not offers and sent[-1][1] is None, "un cambio de tag no lo ofrece"
		sent.clear()
		dcb.update_container(ref, "plex", send=lambda m: sent.append((m, None)))
		assert not offers, "la actualización automática no lo ofrece"
		sent.clear()
		dcb.update_containers([(ref, "plex"), (dcb.make_ref("h_local", "bbbbb"), "sonarr")])
		assert not offers, "varios a la vez tampoco"
	finally:
		store.set("bot.extended_messages", previous)
		(dcb.send_message, dcb.perform_container_update, dcb.auto_update_offer, dcb.runs_latest_image,
		 dcb.delete_message, dcb.update_result_text) = original


def _info(**overrides):
	info = {"name": "plex", "host": None, "own": False, "status": "running", "health": "healthy", "restarts": 0,
			"short_id": "4f2a91c3d7e8", "created": "2026-09-28 10:00", "image": "lscr.io/linuxserver/plex:latest",
			"since_at": time.time() - 3 * 86400 - 60, "version": "1.43.4.10903-e5521bd8c-ls326",
			"image_created": "2026-09-28", "image_size": "405.1MiB", "image_digest": "7a94fbb0a7e8",
			"release_notes_url": None, "registry_url": None, "registry_name": None,
			"has_update": False, "update_versions": (None, None), "update_mode": None, "update_mode_label": None,
			"schedules": [], "networks": [], "shared_by": [], "ports": [], "mounts": []}
	info.update(overrides)
	return info


def test_info_leaves_out_what_it_has_nothing_to_say_about():
	text = formatting.render_container_info(_info())
	assert text.startswith("<h2>🟢 plex</h2>") and "🖥️" not in text, text
	for absent in ("info_update_available", "info_storage", "info_resources"):
		assert i18n.get_text(absent) not in text, (absent, text)
	assert "Compose" not in text, text
	_assert_telegram_html(text, "info mínimo")


def test_info_says_why_it_stopped_and_what_it_is_tied_to():
	text = formatting.render_container_info(_info(
		status="exited", health=None, oom=True, exit_code_text="137 (SIGKILL)", restarts=3,
		restart_policy="on-failure:3", network_of="gluetun", memory_limit=512 * 1024 * 1024, privileged=True,
		compose_project="descargas", compose_service="qbittorrent", depends_on=["gluetun"], dependents=[],
		mounts=[("/srv/<qbit>", "/config", False), ("/mnt/downloads", "/downloads", True)],
		schedules=[("Reinicio <nocturno>", "0 4 * * *")], last_check_at=time.time() - 40 * 60, host="Trappist"))
	assert i18n.get_text("info_oom") in text and "137 (SIGKILL)" in text, text
	assert i18n.get_text("info_uses_network_of") + ": <code>gluetun</code>" in text, text
	assert f"<td>RAM</td><td>{i18n.get_text('info_limit')}: 512.0 MiB</td>" in text and i18n.get_text("info_privileged") in text, text
	assert "&lt;qbit&gt;" in text and "&lt;nocturno&gt;" in text, "lo que escribió el usuario va escapado"
	assert i18n.get_text("info_ago", i18n.get_text("info_minutes", 40)) in text, text
	assert "🖥️ <b>Trappist</b>" in text, text
	_assert_telegram_html(text, "info parado")


def test_info_cuts_long_lists_and_names_durations_in_the_singular_too():
	text = formatting.render_container_info(_info(mounts=[(f"/v{i}", f"/m{i}", False) for i in range(12)],
													since_at=time.time() - 86400 - 5))
	assert text.count("<td><code>/m") == formatting.INFO_LIST_LIMIT, text
	assert i18n.get_text("info_more", 4) in text, text
	assert i18n.get_text("info_day", 1) in text, text


def test_long_versions_go_one_under_the_other_and_short_ones_stay_on_a_line():
	"""linuxserver's versions side by side made a line no phone could show whole."""
	assert formatting.version_lines("v3.2.3", "v3.2.4") == "\nv3.2.3 → <b>v3.2.4</b>"
	assert formatting.version_lines("1.43.4.10903-e5521bd8c-ls326", "1.43.4.10903-e5521bd8c-ls327") == (
		"\n1.43.4.10903-e5521bd8c-ls326\n↓\n<b>1.43.4.10903-e5521bd8c-ls327</b>")
	# The same long version on both sides is one version, on one line.
	assert formatting.version_lines("1.43.4.10903-e5521bd8c-ls326", "1.43.4.10903-e5521bd8c-ls326").count("\n") == 1


def test_a_list_of_updates_is_grouped_by_host_and_only_with_more_than_one():
	pairs = [(dcb.make_ref("h_local", "aaaaa"), "plex"), (dcb.make_ref("h_local", "bbbbb"), "nginx"),
				(dcb.make_ref("h_nas", "ccccc"), "duckdns")]
	original = dcb.store.update_versions
	dcb.store.update_versions = lambda host_id, name: (None, None)
	try:
		_with_hosts(HOST_FIXTURE, unreachable=())
		try:
			text = dcb.buttons.without_buttons(dcb.available_updates_text(pairs))
		finally:
			_restore_hosts()
		body = text.split("\n", 1)[1]
		assert body == (f"🖥️ <b>casa</b>\n{_named('plex', 'nginx')}\n\n"
						f"🖥️ <b>nas</b>\n{_named('duckdns')}"), body
		single = dcb.buttons.without_buttons(dcb.available_updates_text(pairs[:2])).split("\n", 1)[1]
		assert single == _named("plex", "nginx"), single
	finally:
		dcb.store.update_versions = original


def test_the_bot_knows_its_own_version_without_a_label():
	"""Published images before RC8 carry no label, and the bot still knows what it runs."""
	bot = MagicMock(id="a" * 64)
	bot.name = "docker-controller-bot"
	bot.attrs = {"Config": {"Image": "dgongut/docker-controller-bot:latest", "Labels": {}}}
	original = dcb.is_own_container
	dcb.is_own_container = lambda host_id=None, container_id=None, container_name=None: True
	try:
		assert dcb.running_version("h_local", bot) == dcb.VERSION
	finally:
		dcb.is_own_container = original


def test_the_update_list_says_what_each_one_goes_to_and_fits_in_a_message():
	"""Telegram refuses a message over 4096 characters; forty updates did not fit."""
	pairs = [(dcb.make_ref("h_local", f"{i:05d}"), f"servicio-{i}") for i in range(200)]
	original = dcb.store.update_versions
	dcb.store.update_versions = lambda host_id, name: ("1.0.0", "1.0.1")
	try:
		text = dcb.available_updates_text(pairs[:2])
		assert text.startswith(i18n.get_text("available_updates", 2)) and "confirmUpdate|h_local:00000" in text, text
		text = dcb.buttons.without_buttons(text)
		assert "<tr><td>servicio-0</td><td>1.0.0 → <b>1.0.1</b></td></tr>" in text, text
		long = dcb.available_updates_text(pairs)
		assert dcb.buttons.length(long) < 4096, dcb.buttons.length(long)
		assert long.rstrip().endswith(")") and "\n\n… (+" in long, long[-80:]
		_assert_telegram_html(long, "lista larga")
	finally:
		dcb.store.update_versions = original


def test_the_update_cache_keeps_the_versions_until_the_container_is_up_to_date():
	store = dcb.store
	store.set_update_status("h_local", "plex", "plex:latest", True, versions=("1.43.3", "1.43.4"))
	assert store.update_versions("h_local", "plex") == ("1.43.3", "1.43.4")
	dcb.save_container_update_status("plex:latest", "plex", False, "h_local", ("1.43.3", "1.43.4"))
	assert store.update_versions("h_local", "plex") == (None, None), "al día no hay versión pendiente"
	assert store.update_versions("h_local", "nadie") == (None, None)


def test_release_notes_link_to_the_release_or_to_the_list():
	answers = {"https://github.com/home-assistant/core/releases/tag/2026.9.4": 200,
				"https://github.com/immich-app/immich/releases/tag/3.2.4": 404,
				"https://github.com/immich-app/immich/releases/tag/v3.2.4": 200}
	original = dcb.requests.head
	dcb.requests.head = lambda url, **kwargs: MagicMock(status_code=answers.get(url, 404))
	try:
		assert dcb.release_notes_url("https://github.com/home-assistant/core", "2026.9.4") == \
			"https://github.com/home-assistant/core/releases/tag/2026.9.4"
		assert dcb.release_notes_url("https://github.com/immich-app/immich.git", "3.2.4") == \
			"https://github.com/immich-app/immich/releases/tag/v3.2.4"
		assert dcb.release_notes_url("https://github.com/grafana/grafana", "12.0.0") == \
			"https://github.com/grafana/grafana/releases"
		assert dcb.release_notes_url("https://gitlab.com/x/y", "1.0") is None
		assert dcb.release_notes_url(None, "1.0") is None
	finally:
		dcb.requests.head = original


def test_registry_tags_are_offered_newest_first():
	"""
	Alphabetical is what a registry hands over, and its first twenty were
	Home Assistant's 2021 releases: a list of downgrades under a menu that
	reads as one of upgrades.
	"""
	tags = ["2021.5.0", "2021.5.0b1", "2026.9.10", "2026.9.9", "latest", "stable",
			"2026.10.0b2", "v9.1", "v10.0", "dev", "2026.9.9-ls12"]
	ordered = dcb.sort_tags_newest_first(tags)
	# By number: 2026.9.10 after 2026.9.9 alphabetically, v10 after v9.
	assert ordered[:5] == ["2026.9.10", "2026.9.9", "2021.5.0", "v10.0", "v9.1"], ordered
	assert ordered[5:8] == ["dev", "latest", "stable"], ordered
	assert ordered[8:] == ["2026.10.0b2", "2026.9.9-ls12", "2021.5.0b1"], ordered


def test_registry_tags_are_read_to_the_last_page():
	"""The newest sort last alphabetically, so stopping at the first page missed them."""
	pages = {
		"/v2/team/app/tags/list?n=1000": (["1.0", "1.1"], '</v2/team/app/tags/list?last=1.1&n=1000>; rel="next"'),
		"/v2/team/app/tags/list?last=1.1&n=1000": (["2.0"], ""),
	}
	seen = []

	class Response:
		def __init__(self, url):
			path = url.split("nas:5000", 1)[1]
			seen.append(path)
			self.status_code = 200
			self.ok = True
			self._tags, link = pages[path]
			self.headers = {"Link": link} if link else {}

		def json(self):
			return {"tags": self._tags}

	class Session:
		headers = {}

		def get(self, url, **kwargs):
			return Response(url)

	original = dcb.requests.Session
	dcb.requests.Session = Session
	try:
		assert dcb.get_docker_tags_from_registry("nas:5000", "team/app") == ["2.0", "1.1", "1.0"]
		assert len(seen) == 2, seen
	finally:
		dcb.requests.Session = original


# ---------------------------------------------------------------------------
# Pausar un host

def _paused_fixture():
	"""The two-host fixture with `nas` already paused, and the undo."""
	import host_registry

	_with_hosts(HOST_FIXTURE, unreachable=())
	assert host_registry.set_paused("h_nas", True) is True
	return host_registry


def test_a_paused_host_is_left_out_of_every_sweep():
	"""
	The point of a pause: the machine stops being asked anything. Not listed,
	not probed, not swept for updates — and not reported as unreachable either,
	because it is not a failure, it is a decision.
	"""
	host_registry = _paused_fixture()
	asked = []
	original = dcb.DockerManager.list_containers
	dcb.DockerManager.list_containers = lambda self, comando="": (
		asked.append(self.host_id) or [_container("nginx", "running")])
	try:
		sections = dcb.hosts_with_containers()
		assert [entry["id"] for entry, _, _ in sections] == ["h_local"], sections
		assert asked == ["h_local"], f"se preguntó a un host en pausa: {asked}"
		assert dcb.unreachable_hosts(sections) == [], "un host en pausa no es un host caído"

		out = dcb.display_all_hosts(comando="/list")
		assert "nas" not in out, out
		assert host_registry.status_snapshot().get("h_nas") is None, "se sondeó un host en pausa"
	finally:
		dcb.DockerManager.list_containers = original
		_restore_hosts()


def test_a_paused_host_makes_the_bot_single_host_again():
	"""
	The golden rule follows what is in use, not what is configured: while the
	second machine is paused there really is only one answering, so the bot
	stops naming hosts — and starts again the moment it is resumed.
	"""
	host_registry = _paused_fixture()
	try:
		assert host_registry.is_single_host() is True
		assert [entry["id"] for entry in host_registry.hosts()] == ["h_local"]
		assert host_registry.set_paused("h_nas", False) is True
		assert host_registry.is_single_host() is False
	finally:
		_restore_hosts()


def test_a_paused_host_is_still_configured_and_can_be_resumed():
	"""
	Pausing is not removing: the entry keeps its URL and its name, it is still
	on the settings screen — which is where it is resumed from — and its id
	stays taken.
	"""
	host_registry = _paused_fixture()
	try:
		assert host_registry.is_paused("h_nas") is True
		entry = host_registry.host("h_nas")
		assert entry is not None and entry["url"] == "tcp://nas:2375", entry
		assert [h["id"] for h in host_registry.hosts(include_paused=True)] == ["h_local", "h_nas"]

		_text, markup = dcb.build_settings_hosts()
		labels = harness.keyboard_labels(markup)
		assert any("nas" in label and "⏸️" in label for label in labels), labels

		_text, markup = dcb.build_settings_host("h_nas")
		callbacks_shown = harness.keyboard_callbacks(markup)
		assert "settingsHostPause|h_nas" in callbacks_shown, callbacks_shown
		assert i18n.get_text("button_host_resume") in harness.keyboard_labels(markup)
	finally:
		_restore_hosts()


def test_resuming_a_host_repaints_the_text_as_well_as_the_buttons():
	"""
	The screen is one message: leaving the buttons saying "pause" over a body
	still saying "paused" would be the bot contradicting itself. Both come out
	of the same render on purpose, and resuming re-runs the check there and
	then rather than waiting for the next time the screen is opened.
	"""
	host_registry = _paused_fixture()
	try:
		text, markup = dcb.build_settings_host("h_nas")
		assert i18n.get_text("settings_host_paused") in text, text
		assert i18n.get_text("button_host_resume") in harness.keyboard_labels(markup)

		assert host_registry.set_paused("h_nas", False) is True
		text, markup = dcb.build_settings_host("h_nas")
		assert i18n.get_text("settings_host_paused") not in text, text
		assert i18n.get_text("settings_host_ok") in text, text
		labels = harness.keyboard_labels(markup)
		assert i18n.get_text("button_host_pause") in labels, labels
		assert i18n.get_text("button_host_test") in labels, labels
	finally:
		_restore_hosts()


def test_the_local_host_cannot_be_paused():
	"""The same rule as removing it: the bot runs there."""
	_with_hosts(HOST_FIXTURE, unreachable=())
	import host_registry
	try:
		assert host_registry.set_paused("h_local", True) is False
		assert host_registry.is_paused("h_local") is False
		# And the button is not even offered.
		_text, markup = dcb.build_settings_host("h_local")
		assert "settingsHostPause|h_local" not in harness.keyboard_callbacks(markup)
	finally:
		_restore_hosts()


def test_every_schedule_action_explains_itself_in_the_users_language():
	"""
	The picker used to hardcode six buttons reading `run`, `stop`, `restart`...
	in English, while five translated descriptions of exactly those actions sat
	in all eight locales, rendered nowhere. And `prune` had a button with no
	description at all, which is what happens when the row of buttons and the
	list of actions are two different lists.
	"""
	for locale in _locale_names():
		keys = i18n.load_locale(locale)
		for action in dcb.SCHEDULE_ACTIONS:
			assert f"schedule_action_{action}" in keys, (locale, action)


def test_the_start_header_counts_every_host():
	_with_hosts(HOST_FIXTURE, unreachable=())
	original = dcb.DockerManager.list_containers
	dcb.DockerManager.list_containers = lambda self, comando="": (
		[_container("plex", "running"), _container("tautulli", "exited")]
		if self.host_id == "h_nas" else [_container("nginx", "running")])
	try:
		summary = dcb._start_summary()
		assert "3" in summary, summary
		# How many machines those containers came from, so the totals can be read.
		assert f"<td>{dcb.buttons.link(dcb.get_text('start_servers'), 'startHosts')}</td><td>2</td>" in summary, summary
	finally:
		dcb.DockerManager.list_containers = original
		_restore_hosts()


def test_the_start_header_keeps_quiet_about_servers_when_there_is_only_one():
	"""Saying "servers: 1" is noise about a concept a single-host owner never had."""
	_with_hosts([HOST_FIXTURE[0]], unreachable=())
	original = dcb.DockerManager.list_containers
	dcb.DockerManager.list_containers = lambda self, comando="": [_container("sin-novedades", "running")]
	try:
		summary = dcb._start_summary()
		# Each opens what it counts, and what there is none of is only a name.
		assert summary == formatting.table([(dcb.buttons.link(dcb.get_text("start_containers"), "startCommand|list"), 1),
											(dcb.buttons.link(dcb.get_text("start_running"), "startCommand|stop"), 1),
											(dcb.get_text("start_stopped"), 0)]), summary
	finally:
		dcb.DockerManager.list_containers = original
		_restore_hosts()


def test_the_start_header_admits_a_host_it_could_not_reach():
	"""
	The counts are missing that machine's containers: a bare total would show a
	partial count as the whole picture.
	"""
	_with_hosts(HOST_FIXTURE)   # nas caído
	original = dcb.DockerManager.list_containers
	dcb.DockerManager.list_containers = lambda self, comando="": (
		[_container("nginx", "running")] if self.host_id == "h_local"
		else (_ for _ in ()).throw(Exception("no route to host")))
	try:
		summary = dcb._start_summary()
		assert "1/2" in summary, summary
	finally:
		dcb.DockerManager.list_containers = original
		_restore_hosts()


def test_the_start_header_says_so_when_no_host_answers():
	"""
	Zero containers would read as "everything is gone" rather than "I cannot
	see anything".
	"""
	_with_hosts(HOST_FIXTURE)   # los dos con nas caído...
	original = dcb.DockerManager.list_containers
	dcb.DockerManager.list_containers = lambda self, comando="": (_ for _ in ()).throw(Exception("down"))
	try:
		assert dcb._start_summary() == dcb.get_text("starting_no_docker")
	finally:
		dcb.DockerManager.list_containers = original
		_restore_hosts()


def test_a_prune_that_fails_says_so_instead_of_raising():
	"""
	On failure the prune methods returned the message alone and every caller
	unpacked two values: Docker's own "a prune operation is already running"
	became a ValueError, the button answered nothing, and a scheduled prune
	only left a line in the log. An answer with nothing to reclaim raised too.
	"""
	import host_registry
	_with_hosts([HOST_FIXTURE[0]], unreachable=())
	owner = dcb.DockerManager("h_local")
	owner.client = MagicMock()
	original_slow = host_registry.slow_client
	host_registry.slow_client = lambda host_id: owner.client
	busy = Exception("409 Conflict: a prune operation is already running")
	for collection in ("containers", "images", "networks", "volumes"):
		getattr(owner.client, collection).prune.side_effect = busy
	try:
		for kind in ("containers", "images", "networks", "volumes"):
			message, details, cleaned = getattr(owner, f"prune_{kind}")()
			assert details is None and message.startswith(i18n.get_text(f"error_prune_{kind}")), kind
			assert "already running" in message, message
		owner.client.images.prune.side_effect = None
		owner.client.images.prune.return_value = {"ImagesDeleted": None}
		message, details, cleaned = owner.prune_images()
		# Nothing to remove is said as that, with no file: "removed, 0 B freed"
		# read as if there had been something.
		assert details == "" and cleaned is False, (message, details)
		assert message == i18n.get_text("prune_nothing", i18n.get_text("button_images")), message
	finally:
		host_registry.slow_client = original_slow
		_restore_hosts()

	# And the button sends the message, with no file to attach.
	# While it runs a message says so, and it becomes the answer.
	sent, documents, steps = [], [], []
	original = (dcb.manager, dcb.send_message, dcb.send_document, dcb.delete_message)
	failing = MagicMock()
	failing.prune_images.side_effect = lambda: steps.append("prune") or ("falló", None, False)
	dcb.manager = lambda host_id=None: failing

	def sending(**kw):
		sent.append(kw.get("message"))
		steps.append(("send", len(sent)))
		return MagicMock(message_id=90 + len(sent))

	dcb.send_message = sending
	dcb.send_document = lambda **kw: documents.append(kw)
	dcb.delete_message = lambda message_id, chat_id=None, left=None: steps.append(("delete", message_id))
	try:
		callbacks.cb_prune(callback_registry.Context(
			call=MagicMock(id="q"), comando="prune", chatId=1, messageId=2, userId=1,
			multiAction=None, hostId="h_local", containerId=None, action="pruneImages", value="h_local"))
		working = i18n.get_text("prune_working", i18n.get_text("button_images"))
		assert len(sent) == 2 and sent[0].endswith(working) and sent[1] == "falló", sent
		assert documents == [], documents
		assert steps == [("send", 1), "prune", ("delete", 91), ("send", 2)], steps

		# Through the dispatcher, all of it is painted on the confirmation:
		# nothing deleted, and nothing sent. Unless it failed: that is sent,
		# because an edit makes no sound.
		dcb.send_message, dcb.delete_message = original[1], original[3]
		for answer, details, done in (("nada que limpiar", "", ["_edit_message_text_direct"]),
									  ("falló", None, ["_delete_message_direct", "_send_message_direct"])):
			failing.prune_images.side_effect = lambda: (answer, details, False)
			# The same button again, and not a double tap.
			dcb._left_messages.clear()
			calls, add_message = _queue_recorder()
			original_add = dcb.message_queue.add_message
			dcb.message_queue.add_message = add_message
			try:
				_press_as_admin("prune|pruneImages|h_local", 2)
			finally:
				dcb.message_queue.add_message = original_add
			assert [name for name, _ in calls] == ["_edit_message_text_direct"] + done, calls
			assert calls[0][1][1] == 2 and calls[0][1][2].endswith(working) and answer in calls[-1][1], calls
	finally:
		dcb.manager, dcb.send_message, dcb.send_document, dcb.delete_message = original


def test_a_prune_runs_with_the_slow_client_and_says_when_it_ran_out_of_time():
	"""
	The daemon cancels a prune when the client hangs up. With the working
	client's thirty seconds, a slow disk with gigabytes of old images had every
	/prune cut short: nothing was freed, so the next one failed the same way,
	and the message sent the user to the logs for an error they could not fix.
	"""
	import host_registry
	import requests
	_with_hosts([HOST_FIXTURE[0]], unreachable=())
	owner = dcb.DockerManager("h_local")
	owner.client = MagicMock()
	slow = MagicMock()
	original_slow = host_registry.slow_client
	host_registry.slow_client = lambda host_id: slow
	try:
		slow.images.prune.return_value = {"SpaceReclaimed": 1024}
		message, details, cleaned = owner.prune_images()
		assert details is not None and cleaned, message
		slow.images.prune.assert_called_once_with(filters={'dangling': False})
		owner.client.images.prune.assert_not_called()

		slow.images.prune.side_effect = requests.exceptions.ReadTimeout(
			"UnixHTTPConnectionPool(host='localhost', port=None): Read timed out. (read timeout=600)")
		message, details, cleaned = owner.prune_images()
		minutes = str(host_registry.SLOW_TIMEOUT_SECONDS // 60)
		assert details is None, message
		assert message == i18n.get_text("error_prune_timeout", minutes, "docker image prune -a -f"), message

		# The daemon runs one prune at a time: a scheduled one and a /prune
		# can meet, and that deserves its own answer, not "see the logs".
		import docker
		response = MagicMock(status_code=409)
		slow.images.prune.side_effect = docker.errors.APIError(
			"409 Client Error: Conflict", response=response,
			explanation="a prune operation is already running")
		message, details, cleaned = owner.prune_images()
		assert details is None and message == i18n.get_text("error_prune_busy"), message
	finally:
		host_registry.slow_client = original_slow
		_restore_hosts()


def test_the_slow_client_waits_longer_and_is_dropped_with_the_others():
	"""
	Raising the working timeout instead would leave a host that stops answering
	looking frozen for ten minutes. And a slow client left behind by drop()
	would prune through a connection the rest of the bot already gave up on.
	"""
	import copy
	import docker
	import host_registry

	asked = []

	def sdk(base_url=None, timeout=None, **kwargs):
		asked.append(timeout)
		return MagicMock()

	docker.DockerClient = sdk
	store.set("hosts", copy.deepcopy(HOST_FIXTURE))
	host_registry.reset()
	try:
		first = host_registry.slow_client("h_nas")
		assert asked == [host_registry.SLOW_TIMEOUT_SECONDS], asked
		assert host_registry.SLOW_TIMEOUT_SECONDS > host_registry.DEFAULT_TIMEOUT_SECONDS
		assert host_registry.slow_client("h_nas") is first, "debe cachearse"
		assert host_registry.client("h_nas") is not first
		host_registry.drop("h_nas")
		assert host_registry.slow_client("h_nas") is not first

		# The update's own, in between: long enough for a slow disk, short
		# enough that a host gone halfway does not keep it ten minutes a step.
		asked.clear()
		updating = host_registry.update_client("h_nas")
		assert asked == [host_registry.UPDATE_TIMEOUT_SECONDS], asked
		assert (host_registry.DEFAULT_TIMEOUT_SECONDS < host_registry.UPDATE_TIMEOUT_SECONDS
				< host_registry.SLOW_TIMEOUT_SECONDS)
		assert host_registry.update_client("h_nas") is updating, "debe cachearse"
		host_registry.drop("h_nas")
		assert host_registry.update_client("h_nas") is not updating
	finally:
		_restore_hosts()


def test_container_output_does_not_break_the_log_message():
	"""
	The logs go inside <pre><code> in a message parsed as HTML, and what a
	container prints is nobody's decision but its own: an unescaped "<" would
	have Telegram reject the message and the user would be told the logs could
	not be read, for a container that is working fine.
	"""
	_with_hosts([HOST_FIXTURE[0]], unreachable=())
	manager = dcb.DockerManager("h_local")
	noisy = MagicMock()
	noisy.logs.return_value = b"<script>alert(1)</script> & </code></pre>"
	manager.client = MagicMock()
	manager.client.containers.get.return_value = noisy
	try:
		text = manager.show_logs("abc123", "plex")
		assert "&lt;script&gt;" in text
		assert "<script>" not in text
		# The markup the template itself puts around the output stays.
		assert text.count("<pre><code>") == 1
		assert text.count("</code></pre>") == 1
	finally:
		_restore_hosts()


# ---------------------------------------------------------------------------
# Managing hosts
# ---------------------------------------------------------------------------

def _container(name, status, image=None):
	"""A stand-in for a docker-py container, with what the renderer reads."""
	fake = MagicMock()
	fake.name = name
	fake.status = status
	fake.id = f"{abs(hash(name)) % 0xfffffffff:09x}"
	fake.labels = {}
	fake.attrs = {"Config": {"Image": image or f"{name}:latest"}}
	return fake


HOST_FIXTURE = [
	{"id": "h_local", "alias": "casa", "url": "unix:///var/run/docker.sock", "local": True},
	{"id": "h_nas", "alias": "nas", "url": "tcp://nas:2375"},
]


def _with_hosts(hosts, unreachable=("nas",)):
	"""
	Points the registry at `hosts`, with the named ones failing to answer.

	Deep-copied: store.set keeps the object it is given, so a test that renames
	a host would otherwise mutate the shared fixture and break whichever test
	runs next.
	"""
	import copy
	import docker
	import host_registry

	hosts = copy.deepcopy(hosts)

	def sdk(base_url=None, **kwargs):
		fake = MagicMock()
		if any(name in (base_url or "") for name in unreachable):
			# Everything fails, not just the ping: nothing pings before using a
			# client, so a host is excluded by the call itself failing.
			down = Exception("no route to host")
			fake.ping.side_effect = down
			fake.info.side_effect = down
			fake.containers.get.side_effect = down
			fake.containers.list.side_effect = down
			fake.api.containers.side_effect = down
		return fake

	docker.DockerClient = sdk
	store.set("hosts", hosts)
	host_registry.reset()
	return host_registry


def _restore_hosts():
	import docker
	import host_registry
	docker.DockerClient = lambda *a, **kw: MagicMock()
	store.set("hosts", [HOST_FIXTURE[0]])
	host_registry.reset()


def test_asking_if_a_host_is_there_gives_up_sooner_than_working_on_it():
	"""
	The SDK applies its timeout to every request, not just to connecting, so
	one number cannot serve both jobs: an /exec has to be allowed to run for as
	long as the command takes, while a menu must not spend that long finding
	out a machine is unplugged.
	"""
	import copy
	import docker
	import host_registry

	asked = []

	def sdk(base_url=None, timeout=None, **kwargs):
		asked.append((base_url, timeout))
		return MagicMock()

	docker.DockerClient = sdk
	store.set("hosts", copy.deepcopy(HOST_FIXTURE))
	host_registry.reset()
	try:
		host_registry.ping("h_nas")
		host_registry.client("h_nas")
		timeouts = dict((url, timeout) for url, timeout in asked)
		assert timeouts["tcp://nas:2375"] == host_registry.DEFAULT_TIMEOUT_SECONDS
		assert host_registry.PROBE_TIMEOUT_SECONDS in [t for _, t in asked]
		assert host_registry.PROBE_TIMEOUT_SECONDS < host_registry.DEFAULT_TIMEOUT_SECONDS

		# And the probe is not what callers end up operating through.
		working = host_registry.client("h_nas")
		assert working is not host_registry.probe_client("h_nas")
	finally:
		_restore_hosts()


def test_dropping_a_host_forgets_the_probe_too():
	"""
	Leaving the probe behind means the next check answers about a connection
	the rest of the bot has already given up on.
	"""
	import copy
	import docker
	import host_registry

	docker.DockerClient = lambda **kwargs: MagicMock()
	store.set("hosts", copy.deepcopy(HOST_FIXTURE))
	host_registry.reset()
	try:
		first = host_registry.probe_client("h_nas")
		assert host_registry.probe_client("h_nas") is first, "debe cachearse"
		host_registry.drop("h_nas")
		assert host_registry.probe_client("h_nas") is not first
	finally:
		_restore_hosts()


def test_reading_what_someone_typed_when_adding_a_host():
	"""
	One prompt instead of two: asking for a name and then a URL is twice the
	taps for something people paste in one go.
	"""
	cases = {
		"nas ssh://dgongut@nas": ("nas", "ssh://dgongut@nas"),
		"ssh://dgongut@nas": ("nas", "ssh://dgongut@nas"),
		"tcp://192.168.1.50:2375": ("192.168.1.50", "tcp://192.168.1.50:2375"),
		"mi nas de casa ssh://root@10.0.0.5": ("mi nas de casa", "ssh://root@10.0.0.5"),
		"unix:///var/run/docker.sock": ("local", "unix:///var/run/docker.sock"),
	}
	for raw, expected in cases.items():
		assert dcb.parse_host_definition(raw) == expected, raw

	for junk in ("hola", "", "   ", "nas"):
		assert dcb.parse_host_definition(junk) == (None, None), junk


def test_the_host_list_shows_who_answers():
	_with_hosts(HOST_FIXTURE)
	try:
		_, markup = dcb.build_settings_hosts()
		styles = harness.keyboard_styles(markup)
		assert styles["🖥️ casa"] == "success" and styles["🖥️ nas"] == "danger", styles
		assert any("Añadir" in label for label in styles), styles
	finally:
		_restore_hosts()


def test_a_dead_host_shows_why():
	"""
	The reason is the whole point of the screen: "does not answer" without it
	leaves nothing to act on.
	"""
	_with_hosts(HOST_FIXTURE)
	try:
		text, _ = dcb.build_settings_host("h_nas")
		assert "no route to host" in text, text
	finally:
		_restore_hosts()


def test_the_local_host_has_no_remove_button():
	"""The bot runs on it, so offering to remove it would be a trap."""
	_with_hosts(HOST_FIXTURE)
	try:
		_, markup = dcb.build_settings_host("h_local")
		assert not any("settingsHostRemove" in c for c in harness.keyboard_callbacks(markup))
		text, _ = dcb.build_settings_host("h_local")
		assert "bot" in text.lower()

		_, markup = dcb.build_settings_host("h_nas")
		assert "settingsHostRemove|h_nas" in harness.keyboard_callbacks(markup)
	finally:
		_restore_hosts()


def test_removing_a_host_is_confirmed_first():
	_with_hosts(HOST_FIXTURE)
	try:
		text, markup = dcb.build_settings_host_remove("h_nas")
		assert "nas" in text
		callbacks = harness.keyboard_callbacks(markup)
		assert "settingsHostRemoveConfirm|h_nas" in callbacks
		# Cancelling goes back to the host, not out of the menu.
		assert "settingsHost|h_nas" in callbacks
	finally:
		_restore_hosts()


def test_an_unknown_host_screen_does_not_crash():
	_with_hosts(HOST_FIXTURE)
	try:
		assert dcb.build_settings_host("h_nope") is None
		assert dcb.build_settings_host_remove("h_nope") is None
	finally:
		_restore_hosts()


def test_an_unreachable_host_is_not_saved():
	"""
	Rejected while the connection details are still in front of the person
	typing them, with the reason shown.
	"""
	registry = _with_hosts([HOST_FIXTURE[0]])
	try:
		said, stored = dcb.apply_settings_text_value("host_add", "nas tcp://nas:2375")
		assert not stored and "nas" in said, said
		assert len(registry.hosts()) == 1, "no debe guardarse"
	finally:
		_restore_hosts()


def test_a_reachable_host_is_saved():
	registry = _with_hosts([HOST_FIXTURE[0]], unreachable=())
	try:
		assert dcb.apply_settings_text_value("host_add", "nas tcp://nas:2375")[1]
		assert [h["alias"] for h in registry.hosts()] == ["casa", "nas"]
		assert registry.hosts()[1]["local"] is False
	finally:
		_restore_hosts()


def test_junk_is_rejected_without_saving():
	registry = _with_hosts([HOST_FIXTURE[0]], unreachable=())
	original = dcb.send_message
	dcb.send_message = lambda *a, **kw: None
	try:
		assert not dcb.apply_settings_text_value("host_add", "esto no es una url")[1]
		assert len(registry.hosts()) == 1
	finally:
		dcb.send_message = original
		_restore_hosts()


def test_renaming_a_host_from_the_menu():
	registry = _with_hosts(HOST_FIXTURE, unreachable=())
	original = dcb.send_message
	dcb.send_message = lambda *a, **kw: None
	try:
		assert dcb.apply_settings_text_value("host_rename:h_nas", "sinologia")[1]
		assert registry.alias("h_nas") == "sinologia"
		# An empty name, or one for a host that is gone, changes nothing.
		assert not dcb.apply_settings_text_value("host_rename:h_nas", "   ")[1]
		assert not dcb.apply_settings_text_value("host_rename:h_nope", "x")[1]
		assert registry.alias("h_nas") == "sinologia"
	finally:
		dcb.send_message = original
		_restore_hosts()


def test_renaming_a_host_does_not_lose_one_added_at_the_same_time():
	"""
	Renaming rewrites the whole host list from a copy it read. Without the
	registry's lock, an add landing in between is written over and the host
	silently disappears from the settings.
	"""
	registry = _with_hosts(HOST_FIXTURE, unreachable=())
	original_set = store.set
	midway = threading.Event()

	def slow_set(key, value):
		# Widens the window between the read and the write, which is the race.
		if key == "hosts" and not midway.is_set():
			midway.set()
			time.sleep(0.05)
		return original_set(key, value)

	adder = threading.Thread(
		target=lambda: (midway.wait(1),
						registry.add_host("nuevo", "tcp://nuevo:2375")))
	store.set = slow_set
	try:
		adder.start()
		registry.rename_host("h_nas", "sinologia")
		adder.join(2)
	finally:
		store.set = original_set

	try:
		aliases = [h["alias"] for h in registry.hosts()]
		assert "sinologia" in aliases, aliases
		assert "nuevo" in aliases, aliases
	finally:
		_restore_hosts()


def test_a_host_name_with_markup_does_not_break_the_message():
	"""
	Aliases are typed by hand, and every screen that names a host is parsed as
	HTML: an unescaped `<` would make Telegram reject the whole message.
	"""
	hosts = [
		HOST_FIXTURE[0],
		{"id": "h_nas", "alias": "<b>nas", "url": "tcp://nas:2375"},
	]
	_with_hosts(hosts, unreachable=())
	try:
		assert dcb.host_alias("h_nas") == "&lt;b&gt;nas"
		assert "<b>nas" not in dcb.host_label("h_nas")
		text, _ = dcb.build_settings_host("h_nas")
		assert "&lt;b&gt;nas" in text
		text, _ = dcb.build_settings_host_remove("h_nas")
		assert "&lt;b&gt;nas" in text
		assert "&lt;b&gt;nas" in dcb.prune_prompt("h_nas")
	finally:
		_restore_hosts()


def test_checking_hosts_does_not_wait_for_them_one_by_one():
	"""
	A menu that pinged hosts in sequence would hang for the sum of their
	timeouts, so opening it with a machine unplugged would look frozen.
	"""
	import host_registry
	slow = [
		{"id": f"h_{index}", "alias": f"host{index}", "url": f"tcp://slow{index}:2375"}
		for index in range(6)
	]
	import docker

	def sdk(base_url=None, **kwargs):
		fake = MagicMock()
		fake.ping.side_effect = lambda: time.sleep(2)
		return fake

	docker.DockerClient = sdk
	store.set("hosts", slow)
	host_registry.reset()
	try:
		started = time.time()
		statuses = host_registry.status_snapshot(deadline_seconds=1)
		elapsed = time.time() - started
		assert elapsed < 2.5, f"tardó {elapsed:.1f}s con 6 hosts lentos"
		assert len(statuses) == 6
		assert all(not ok for ok, _ in statuses.values())
	finally:
		_restore_hosts()


def test_a_host_that_never_answers_does_not_pile_up_threads():
	"""
	Giving up on the deadline does not stop the ping, so without remembering
	the one already running every refresh of the menu would leave another
	thread behind on the same unresponsive machine.
	"""
	import host_registry
	release = threading.Event()
	import docker

	def sdk(base_url=None, **kwargs):
		fake = MagicMock()
		fake.ping.side_effect = lambda: release.wait(10)
		return fake

	docker.DockerClient = sdk
	store.set("hosts", [{"id": "h_slow", "alias": "lento", "url": "tcp://slow:2375"}])
	host_registry.reset()
	try:
		before = threading.active_count()
		for _ in range(5):
			statuses = host_registry.status_snapshot(deadline_seconds=0.1)
			assert statuses["h_slow"][0] is False
		assert threading.active_count() <= before + 1, "un hilo por sondeo"
	finally:
		release.set()
		_restore_hosts()


def test_looking_at_one_host_does_not_wait_for_the_others():
	"""
	build_settings_host used to sweep the whole fleet to draw a single screen,
	so opening the local host waited on every unplugged machine.
	"""
	import host_registry
	_with_hosts(HOST_FIXTURE, unreachable=())
	probed = []
	original = host_registry.status_snapshot

	def spy(deadline_seconds=5, entries=None):
		probed.append([e["id"] for e in (entries or host_registry.hosts())])
		return original(deadline_seconds, entries)

	host_registry.status_snapshot = spy
	try:
		dcb.build_settings_host("h_local")
		assert probed == [["h_local"]], probed
	finally:
		host_registry.status_snapshot = original
		_restore_hosts()


# ---------------------------------------------------------------------------
# Robustness of the dispatcher
# ---------------------------------------------------------------------------

def test_a_press_survives_telegram_not_answering():
	"""
	Reported as "error processing request" when opening the hosts menu. The
	cause was a dropped connection while acknowledging the press: answering is
	cosmetic, and letting it abort turned the action into nothing at all.
	"""
	original = dcb.bot.answer_callback_query

	def dropped(*args, **kwargs):
		raise Exception("SSLEOFError: EOF occurred in violation of protocol")

	dcb.bot.answer_callback_query = dropped
	try:
		assert dcb.answer_callback_quietly("whatever") is False, "debe tragarse el fallo"
	finally:
		dcb.bot.answer_callback_query = original

	# And it reports success when Telegram does answer.
	dcb.bot.answer_callback_query = lambda *a, **kw: True
	try:
		assert dcb.answer_callback_quietly("whatever") is True
	finally:
		dcb.bot.answer_callback_query = original


def test_nothing_answers_a_callback_without_the_guard():
	"""
	Every acknowledgement goes through the guard, or one of them can still
	abort a press the next time the network hiccups.
	"""
	for filename in ("core.py", "callbacks.py", "commands.py"):
		source = io.open(os.path.join(harness.SRC, filename), encoding="utf-8").read()
		for line_number, line in enumerate(source.split("\n"), start=1):
			if "answer_callback_query(" in line and "def " not in line:
				assert "answer_callback_quietly" in line or "bot.answer_callback_query(callback_id" in line, \
					f"{filename}:{line_number} responde sin la guarda: {line.strip()}"


# ---------------------------------------------------------------------------
# The callback registry
# ---------------------------------------------------------------------------

def _all_keyboards():
	store.set("bot.notification_channel", "-1")
	keyboards = [
		dcb.build_settings()[1],
		dcb.build_settings_updates()[1],
		dcb.buttons.plain_markup(*dcb.build_start_menu()),
		dcb.build_language_keyboard(),
		dcb.build_language_keyboard(with_back=False, mark_current=False),
		harness.capture_edit(dcb, dcb.show_settings_language, 1, 2)[1],
		harness.capture_edit(dcb, dcb.show_settings_columns, 1, 2)[1],
	]

	# The host screens, with one host down so its remove path shows up too.
	import host_registry
	previous = store.get("hosts")
	store.set("hosts", HOST_FIXTURE)
	host_registry.reset()
	keyboards.append(dcb.build_settings_hosts()[1])
	keyboards.append(dcb.build_settings_host("h_local")[1])
	keyboards.append(dcb.build_settings_host("h_nas")[1])
	keyboards.append(dcb.build_settings_host_remove("h_nas")[1])
	store.set("hosts", previous)
	host_registry.reset()

	store.set("bot.notification_channel", "")
	return keyboards


def test_every_button_parses_and_fits():
	"""
	Telegram caps callback_data at 64 bytes, and a button whose callback is not
	registered does nothing at all when pressed.
	"""
	for markup in _all_keyboards():
		for data in harness.keyboard_callbacks(markup):
			assert len(data.encode()) <= 64, data
			callback_registry.parse(data)


def test_anything_that_repaints_in_place_keeps_its_message():
	"""
	The dispatcher deletes the message a press came from unless the callback
	says otherwise. Forgetting that flag is exactly how the settings menu shipped
	broken once: the handler ran, then edited a message that was already gone.
	"""
	# The ones that deliberately hand the message over to something else: a
	# text prompt, or whatever a command opens.
	replaces_message = {"settingsAskInterval", "settingsAskChannel", "cancelTextInput",
						"settingsHostAdd", "settingsHostRename", "settingsHostUrl",
						"cerrar"}
	emitted = set()
	for markup in _all_keyboards():
		for data in harness.keyboard_callbacks(markup):
			emitted.add(callback_registry.parse(data)[0].name)

	orphans = {name for name in emitted - replaces_message
				if not callback_registry.get(name).keeps_message}
	assert not orphans, f"estos botones se borrarían el mensaje antes de repintarlo: {sorted(orphans)}"


def test_the_registry_matches_4_2_0_exactly():
	"""
	The metadata used to live in four dictionaries in config.py. This compares
	the registry against a frozen snapshot of them, so a refactor cannot quietly
	change how a button behaves.
	"""
	with io.open(os.path.join(harness.DATA, "callbacks_4.2.0.json"), encoding="utf-8") as handle:
		baseline = json.load(handle)

	registry = callback_registry.specs()
	for name in baseline["_dead_in_4_2_0"]:
		assert name not in registry, f"{name} era una declaración muerta"
	removed = set(baseline["_removed_after_4_2_0"])
	for name in removed:
		assert name not in registry, f"{name} se quitó a propósito y ha vuelto"

	missing = set(baseline["callbacks"]) - set(registry) - removed
	assert not missing, f"callbacks de 4.2.0 perdidos: {sorted(missing)}"

	for name, expected in sorted(baseline["callbacks"].items()):
		if name in removed:
			continue
		spec = registry[name]
		assert list(spec.params) == expected["params"], f"{name}: params"
		assert spec.keeps_message == expected["keeps_message"], f"{name}: keeps_message"
		assert spec.project_arg == expected["project_arg"], f"{name}: project_arg"
		assert spec.multi_action == expected["multi_action"], f"{name}: multi_action"


def test_the_callbacks_added_after_4_2_0():
	expected = {
		"settings": (True, ()), "settingsToggle": (True, ("field",)),
		"settingsLanguage": (True, ()), "settingsSetLanguage": (True, ("value",)),
		"settingsColumns": (True, ()), "settingsSetColumns": (True, ("value",)),
		"settingsClearChannel": (True, ()), "settingsUpdates": (True, ()),
		"settingsAskInterval": (False, ()), "settingsAskChannel": (False, ()),
		"cancelTextInput": (False, ()),
		"startMenu": (True, ()), "startCategory": (True, ("value",)),
		"startCommand": (True, ("value",)),
	}
	for name, (keeps, params) in expected.items():
		spec = callback_registry.get(name)
		assert spec is not None, f"{name} no está registrado"
		assert spec.keeps_message == keeps, f"{name}: keeps_message"
		assert tuple(spec.params) == params, f"{name}: params"


def test_project_navigation_is_generated():
	"""
	22 callbacks with two distinct bodies between them, each needing entries in
	several registries. Adding an action used to mean ten edits in two files.
	"""
	generated = {f"enter{a}Project" for a in callbacks.PROJECT_NAVIGATION_ACTIONS}
	generated |= {f"backTo{a}Level1" for a in callbacks.PROJECT_NAVIGATION_ACTIONS}
	assert len(generated) == 2 * len(callbacks.PROJECT_NAVIGATION_ACTIONS)

	for name in generated:
		spec = callback_registry.get(name)
		assert spec is not None, f"la fábrica no registró {name}"
		assert spec.keeps_message, f"{name} debe repintar en sitio"

	# Compose stays hand-written: the generic keyboard builder redirects a
	# stopped container's button to `run`, which for /compose would start the
	# container instead of showing its compose file.


def test_every_registered_callback_has_a_handler():
	for name, spec in callback_registry.specs().items():
		assert callable(spec.handler), name


def test_parse_rejects_the_unknown_and_the_malformed():
	for data, expected in (("doesNotExist", "NOT IN PATTERN"),
							("settingsToggle", "INCORRECT LENGTH")):
		try:
			callback_registry.parse(data)
			raise AssertionError(f"{data} debería lanzar")
		except ValueError as error:
			assert expected in str(error), error

	spec, args = callback_registry.parse("settingsToggle|check_updates")
	assert spec.name == "settingsToggle"
	assert args == {"field": "check_updates"}


def test_no_link_is_broken():
	"""
	Three locales shipped a dead DockerHub link and a dead GitHub one: the URLs
	had a space inside them (`hub.docker.com /r/...`), which no reader would
	ever report as a bug in a translation. And one of them wrote the link in
	Markdown, which the bot sends as HTML: the user saw the brackets and the
	raw URL.
	"""
	problems = []
	for locale, key, text in _all_locale_strings():
		for href in re.findall(r"""<a\s+href=["']([^"']*)["']""", text):
			if re.search(r"\s", href):
				problems.append(f"  {locale}: {key} tiene un espacio en {href!r}")
			if not href.startswith(("http://", "https://", "tg://")):
				problems.append(f"  {locale}: {key} tiene un href raro: {href!r}")
		for markdown in re.findall(r"\[[^\]]+\]\s*\((https?://[^)]+)\)", text):
			problems.append(f"  {locale}: {key} escribe el enlace en Markdown: {markdown!r}")

	assert not problems, "enlaces roto:\n" + "\n".join(problems)


def test_no_locale_invents_or_loses_a_link():
	"""
	Every locale points at the same places. A URL that only exists in one
	language is either a typo or a link somebody forgot to update, and the only
	way to find out is to tap it in that language.

	The exception is `version`, where a translator adds a credit to their own
	profile. Those are theirs, not the project's.
	"""
	reference = {}
	for locale, key, text in _all_locale_strings():
		if locale != "es":
			continue
		reference[key] = set(re.findall(r"""<a\s+href=["']([^"']*)["']""", text))

	problems = []
	for locale, key, text in _all_locale_strings():
		if locale == "es" or key not in reference or key == "version":
			continue
		here = set(re.findall(r"""<a\s+href=["']([^"']*)["']""", text))
		for url in here - reference[key]:
			problems.append(f"  {locale}: {key} apunta a {url!r}, que no está en es")
		for url in reference[key] - here:
			problems.append(f"  {locale}: {key} ha perdido {url!r}")

	assert not problems, "enlaces que no cuadran con el español:\n" + "\n".join(problems)


# Where a locale legitimately carries different markup from the Spanish one.
# Each of these is a real reason, not a shrug: everything else that differs is
# markup that drifted.
MARKUP_EXCEPTIONS = {
	# Shown at first boot, before the bot knows which language to use, so the
	# Spanish one asks in two languages at once. The rest, reached only once a
	# language is set, ask in that language alone.
	("settings_choose_language",): ("cat", "de", "en", "gl", "it", "nl", "ru"),
	# German word order splits the verb around the container name, so the
	# italics come in two pieces instead of one.
	("obtaining_info", "restarting"): ("de",),
	# The Dutch translator credits their own profile with an extra link.
	("version",): ("nl",),
}


def _markup_is_excepted(key, locale):
	return any(key in keys and locale in locales
				for keys, locales in MARKUP_EXCEPTIONS.items())


def test_a_translation_keeps_the_markup_of_the_original():
	"""
	Seven of the eight locales shipped the /schedule usage example with its cron
	expressions eaten: `0 1 * * *` had become `0 1 <b> </b> <b>`, because at
	some point the strings went through something that read `*` as emphasis.
	The tags stayed balanced, so nothing complained, and every language except
	Spanish showed a broken example of the very thing it was explaining.

	Counting tags per key against the Spanish original catches that, and the
	general case of markup drifting in one language only.
	"""
	base = i18n.load_locale("es")
	tags = ("b", "i", "u", "code", "pre", "a")
	problems = []
	for locale, key, text in _all_locale_strings():
		if locale == "es" or key not in base or _markup_is_excepted(key, locale):
			continue
		for tag in tags:
			mine = len(re.findall(rf"<{tag}(?:\s[^>]*)?>", text))
			theirs = len(re.findall(rf"<{tag}(?:\s[^>]*)?>", base[key]))
			if mine != theirs:
				problems.append(
					f"  {locale}: {key} tiene {mine} <{tag}> y el español {theirs}")

	assert not problems, "marcado que no cuadra con el español:\n" + "\n".join(problems)


def test_the_cron_examples_survive_in_every_language():
	"""
	The specific thing the markup check found, pinned on its own: the
	question that asks for the cron is the help the user gets on its syntax,
	and an example without its asterisks teaches the wrong format.
	"""
	for locale in _locale_names():
		text = i18n.load_locale(locale)["schedule_ask_cron"]
		assert "'0 0 * * *'" in text, f"{locale}: el ejemplo de cron ha perdido sus asteriscos"
		assert text.count("<tr><td><code>@") == 6, f"{locale}: faltan atajos"


def _named(*names):
	"""How a list of updates shows containers with no version to say."""
	return formatting.bullets(f"<b>{name}</b>" for name in names) if len(names) > 1 else f"<b>{names[0]}</b>"


def _batch_stubs(results, extended=False, own=(), current=()):
	"""
	Stands in for everything an update batch touches, and records it.

	`results` maps a container name to whether its update succeeds; `own`
	names the ones that count as the bot itself, and `current` the ones
	already running their newest image.
	"""
	calls, sent, edited, deleted = [], [], [], []

	class Sent:
		def __init__(self, n):
			self.message_id = n
			self.chat = type("Chat", (), {"id": 1})()

	def perform(ref, name, tag=None, send_fn=None, hold_events=False):
		calls.append((name, hold_events, send_fn is None))
		return dcb.UpdateOutcome(results.get(name, True), "")

	def send(message=None, **kw):
		sent.append(message)
		return Sent(len(sent))

	originals = {name: getattr(dcb, name) for name in (
		"perform_container_update", "send_message", "edit_message_text",
		"delete_message", "is_own_container", "runs_latest_image")}
	dcb.runs_latest_image = lambda ref, name: name in current
	dcb.perform_container_update = perform
	dcb.send_message = send
	dcb.edit_message_text = lambda text, chat_id, message_id, **kw: edited.append(text)
	dcb.delete_message = lambda message_id, chat_id=None, left=None: deleted.append(message_id)
	dcb.is_own_container = lambda host_id=None, container_id=None, container_name=None: container_name in own
	previous = store.get("bot.extended_messages")
	store.set("bot.extended_messages", extended)

	def restore():
		for name, value in originals.items():
			setattr(dcb, name, value)
		store.set("bot.extended_messages", previous)

	return calls, sent, edited, deleted, restore


def _opened(*names):
	"""The same, of the containers of _targets: each opens its /info."""
	links = [f"<b>{dcb.buttons.link(name, f'open|{ref}')}</b>" for ref, name in _targets(*names)]
	return formatting.bullets(links) if len(links) > 1 else links[0]


def _targets(*names):
	return [(dcb.make_ref("h_local", f"id{n}"), n) for n in names]


def test_an_update_batch_ends_in_one_summary_naming_what_failed():
	"""
	The complaint behind it: forty updates across ten hosts, each announcing
	its progress, its result and three events. Without extended messages that
	is now one progress message, edited as it goes, and one summary.
	"""
	calls, sent, edited, deleted, restore = _batch_stubs({"plex": False})
	try:
		dcb.update_containers(_targets("nginx", "plex", "sonarr"))
		assert [c[0] for c in calls] == ["nginx", "plex", "sonarr"]
		assert all(hold for _, hold, _ in calls), "los eventos no se retuvieron"
		assert not any(default for _, _, default in calls), "se usó el send_fn de siempre"

		# One progress message plus the summary, and the progress one is gone.
		assert len(sent) == 2, sent
		assert len(edited) == 2, edited
		assert deleted == [1]
		summary = sent[-1]
		assert summary.startswith(dcb.with_failures(i18n.get_text("updated_batch", 2, 3))) and "✅" not in summary, summary
		assert i18n.get_text("updated_batch_failed") in summary, summary
		ok_part, failed_part = summary.split(i18n.get_text("updated_batch_failed"))
		assert _opened("nginx", "sonarr") in ok_part and "plex" not in ok_part, summary
		assert _opened("plex") in failed_part and "nginx" not in failed_part, summary
	finally:
		restore()


def test_a_batch_where_everything_worked_says_nothing_failed():
	calls, sent, edited, deleted, restore = _batch_stubs({})
	try:
		dcb.update_containers(_targets("nginx", "plex"))
		assert sent[-1] == i18n.get_text("updated_batch", 2, 2) + "\n" + _opened("nginx", "plex"), sent[-1]
	finally:
		restore()


def test_a_batch_accounts_for_what_was_up_to_date_or_gone():
	"""
	Three ticked, one of them updated from outside the bot in the meantime:
	the summary said "2/2" and a loose "8189d does not exist" sat apart.
	"""
	calls, sent, edited, deleted, restore = _batch_stubs({})
	try:
		dcb.update_containers(_targets("nginx", "plex"),
			up_to_date=_targets("sonarr"), missing=[("h_local", "radarr")])
		assert [c[0] for c in calls] == ["nginx", "plex"], calls
		assert sent[-1] == (dcb.with_failures(i18n.get_text("updated_batch", 2, 4)) + "\n" + _opened("nginx", "plex")
			+ i18n.get_text("updated_batch_failed") + "\n" + _named("radarr")
			+ i18n.get_text("updated_batch_up_to_date") + "\n" + _opened("sonarr")), sent[-1]

		# Nothing left to update at all: no progress message, still a result.
		sent.clear()
		dcb.update_containers([], up_to_date=_targets("sonarr"))
		assert sent == [i18n.get_text("updated_one_up_to_date") + "\n" + _opened("sonarr")], sent
	finally:
		restore()


def test_a_container_already_on_its_newest_image_is_not_updated_again():
	"""
	Updated from outside the bot, it still read as pending until the next
	check, hours away, and the batch pulled nothing new and recreated it.
	"""
	calls, sent, edited, deleted, restore = _batch_stubs({}, current=("plex",))
	try:
		dcb.update_containers(_targets("nginx", "plex"))
		assert [c[0] for c in calls] == ["nginx"], calls
		assert sent[-1] == (i18n.get_text("updated_batch", 1, 2) + "\n" + _opened("nginx")
			+ i18n.get_text("updated_batch_up_to_date") + "\n" + _opened("plex")), sent[-1]

		# The same on its own, from the button of a single update.
		sent.clear(); calls.clear()
		dcb.update_container(*_targets("plex")[0])
		assert calls == [] and sent == [i18n.get_text("updated_one_up_to_date") + "\n" + _opened("plex")], sent

		# A new tag is another image: what the old one runs says nothing.
		sent.clear()
		dcb.update_container(*_targets("plex")[0], tag="2.0")
		assert [c[0] for c in calls] == ["plex"], calls
	finally:
		restore()


def test_runs_latest_image_compares_with_what_the_tag_points_at_here():
	"""The check pulls what it finds, so the local tag is the newest image known."""
	saved = []
	container = MagicMock()
	container.name = "plex"
	container.attrs = {"Config": {"Image": "plexinc/pms:latest"}}
	container.image.id = "sha256:new"
	owner = MagicMock(host_id="h_local")
	owner.client.images.get = lambda image: MagicMock(id="sha256:new" if image == "plexinc/pms:latest" else "x")
	original = (dcb.find_live_container, dcb.save_container_update_status)
	dcb.find_live_container = lambda ref, name: (owner, container)
	dcb.save_container_update_status = lambda image, name, has_update, host_id=None, versions=None: (
		saved.append((image, name, has_update, host_id)))
	ref = dcb.make_ref("h_local", "aaaaa")
	try:
		assert dcb.runs_latest_image(ref, "plex")
		assert saved == [("plexinc/pms:latest", "plex", False, "h_local")], saved

		saved.clear()
		container.image.id = "sha256:old"
		assert not dcb.runs_latest_image(ref, "plex")
		assert saved == [], "se marcó al día uno con la imagen vieja"

		owner.client.images.get = MagicMock(side_effect=Exception("no such image"))
		assert not dcb.runs_latest_image(ref, "plex")

		dcb.find_live_container = lambda ref, name: (None, None)
		assert not dcb.runs_latest_image(ref, "plex")
	finally:
		(dcb.find_live_container, dcb.save_container_update_status) = original


def test_extended_messages_keep_the_step_by_step_updates():
	"""Whoever turned them on asked for every step, so the batch stays out of it."""
	calls, sent, edited, deleted, restore = _batch_stubs({}, extended=True)
	try:
		dcb.update_containers(_targets("nginx", "plex"))
		assert calls == [("nginx", False, True), ("plex", False, True)], calls
		assert sent == [], "se mandó un resumen con los mensajes extendidos"
	finally:
		restore()


def test_the_bot_updates_itself_last_and_outside_the_summary():
	"""
	Updating the bot recreates it. First in the batch, as the sort used to put
	it, the rest would never run; inside the summary, the summary would never
	arrive.
	"""
	calls, sent, edited, deleted, restore = _batch_stubs({}, own=("docker-controller-bot",))
	try:
		dcb.update_containers(_targets("docker-controller-bot", "nginx"))
		assert calls == [("nginx", True, False), ("docker-controller-bot", False, True)], calls
		assert sent[-1] == i18n.get_text("updated_one") + "\n" + _opened("nginx"), sent
	finally:
		restore()


def test_a_batch_deletes_the_old_images_once_it_is_over():
	"""
	Deleted at the end of each update, an old image held the batch up: on a
	slow Unraid disk Docker took more than the client's thirty seconds, and
	still busy with it, kept the next request hanging for thirty more. A
	minute between Ghost-Bitnarios and the next container. Now they are
	deleted once the batch is over, before the bot updates itself, and an
	image two of its containers ran is deleted once.
	"""
	calls, sent, edited, deleted, restore = _batch_stubs({}, own=("docker-controller-bot",))
	stub = dcb.perform_container_update
	removed, seen = [], []

	def perform(ref, name, tag=None, send_fn=None, hold_events=False):
		seen.append((name, list(removed)))
		# As the real one does: each update holds its own back, too.
		with dcb.old_images_deleted_afterwards():
			if name != "docker-controller-bot":
				dcb.delete_old_image_later("h_local", "sha256:ghost")
		return stub(ref, name, tag=tag, send_fn=send_fn, hold_events=hold_events)

	original_delete = dcb.delete_old_images
	dcb.perform_container_update = perform
	dcb.delete_old_images = lambda images: removed.append(list(images))
	try:
		dcb.update_containers(_targets("Ghost", "Ghost-Bitnarios", "docker-controller-bot"))
		assert seen == [("Ghost", []), ("Ghost-Bitnarios", []),
						("docker-controller-bot", [[("h_local", "sha256:ghost")]])], seen
		assert removed == [[("h_local", "sha256:ghost")]], removed
	finally:
		dcb.delete_old_images = original_delete
		restore()


def test_old_images_are_deleted_in_the_background_through_the_slow_client():
	"""
	Nothing waits on the deletion any more, so it goes through the client the
	prunes use, which waits minutes rather than thirty seconds. One already
	gone or one that fails does not stop the rest, and outside any update or
	batch an image is deleted right away.
	"""
	import docker
	import host_registry
	import requests
	slow = MagicMock()
	slow.images.remove.side_effect = [
		None,
		docker.errors.ImageNotFound("No such image: sha256:b"),
		requests.exceptions.ReadTimeout("Read timed out. (read timeout=600)"),
		None,
	]
	done = threading.Event()
	original_slow, original_body = host_registry.slow_client, dcb._delete_old_images

	def body(images):
		try:
			original_body(images)
		finally:
			done.set()

	host_registry.slow_client = lambda host_id: slow
	dcb._delete_old_images = body
	try:
		dcb.delete_old_image_later("h_local", "sha256:a")
		assert done.wait(5), "no se borró sin lote"
		done.clear()
		dcb.delete_old_images([("h_local", "sha256:b"), ("h_local", "sha256:c"), ("h_local", "sha256:d")])
		assert done.wait(5)
		removed = [c.args[0] for c in slow.images.remove.call_args_list]
		assert removed == ["sha256:a", "sha256:b", "sha256:c", "sha256:d"], removed
	finally:
		host_registry.slow_client, dcb._delete_old_images = original_slow, original_body


def test_a_single_update_reads_like_a_batch_of_one():
	"""
	One update used to leave its result plus a "stopped", "created" and
	"started" behind. It is a batch now: one progress message, without a
	"(1/1)" to count, and a summary.
	"""
	calls, sent, edited, deleted, restore = _batch_stubs({})
	try:
		ref, name = _targets("nginx")[0]
		dcb.update_container(ref, name)
		assert calls == [("nginx", True, False)], calls
		assert sent[0] == i18n.get_text("updating", "nginx"), sent
		assert deleted == [1]
		assert sent[-1] == i18n.get_text("updated_one") + "\n" + _opened("nginx"), sent
	finally:
		restore()
	calls, sent, edited, deleted, restore = _batch_stubs({"nginx": False})
	try:
		dcb.update_container(ref, name)
		assert sent[-1] == i18n.get_text("updated_one_failed") + "\n" + _opened("nginx"), sent
	finally:
		restore()


def test_a_single_update_of_the_bot_or_with_extended_messages_keeps_its_messages():
	"""The bot's summary would never arrive, and extended messages ask for every step."""
	calls, sent, edited, deleted, restore = _batch_stubs({}, own=("docker-controller-bot",))
	try:
		ref, name = _targets("docker-controller-bot")[0]
		dcb.update_container(ref, name)
		assert calls == [("docker-controller-bot", False, False)], calls
		assert sent == [], sent
	finally:
		restore()
	calls, sent, edited, deleted, restore = _batch_stubs({}, extended=True)
	try:
		ref, name = _targets("nginx")[0]
		dcb.update_container(ref, name)
		assert calls == [("nginx", False, False)], calls
		assert sent == [], sent
	finally:
		restore()


def test_an_update_holds_its_events_only_while_it_runs():
	"""
	The event monitor reads the hold on another thread, so what matters is
	that it is in place during the update and released afterwards — with the
	grace that lets a late "started" still be swallowed.
	"""
	seen = []

	class Owner:
		host_id = "h_local"
		# Not found, so there is no Compose project to restart dependents of.
		client = MagicMock()
		client.containers.get.side_effect = Exception("gone")

		def update(self, **kw):
			seen.append((dcb.container_events_held("h_local", "nginx"),
						dcb.container_events_held("h_local", "nginx_old")))
			return i18n.get_text("updated_container", "nginx")

	original_manager = dcb.manager
	dcb.manager = lambda host_id=None: Owner()
	grace = dcb.HELD_EVENTS_GRACE_SECONDS
	try:
		ref = dcb.make_ref("h_local", "abcde")
		ok, _ = dcb.perform_container_update(ref, "nginx", send_fn=lambda msg: None, hold_events=True)
		assert ok
		assert seen == [("updating", "updating")], seen
		assert dcb.container_events_held("h_local", "nginx") == "settling", "la gracia no se aplicó"

		dcb.HELD_EVENTS_GRACE_SECONDS = 0
		dcb.release_container_events("h_local", ["nginx", "nginx_old"])
		assert not dcb.container_events_held("h_local", "nginx")
		assert not dcb.container_events_held("h_local", "nginx_old")

		# Without the flag nothing is held at all.
		seen.clear()
		dcb.perform_container_update(ref, "nginx", send_fn=lambda msg: None)
		assert seen == [(None, None)], seen
	finally:
		dcb.manager = original_manager
		dcb.HELD_EVENTS_GRACE_SECONDS = grace


def test_the_progress_of_a_batch_shows_each_container_and_how_far_it_got():
	"""It said "Updating (2/3)" and one name: not what was done, nor what was left."""
	targets = [(dcb.make_ref("h_local", "aaaaa"), "cache"), (dcb.make_ref("h_local", "bbbbb"), "db"),
				(dcb.make_ref("h_nas", "ccccc"), "plex"), (dcb.make_ref("h_nas", "ddddd"), "vpn")]
	_with_hosts(HOST_FIXTURE, unreachable=())
	try:
		assert dcb._batch_progress_text(targets, [True, False]) == "\n".join((
			i18n.get_text("updating_batch", 3, 4), "🖥️ <b>casa</b>", formatting.bullets(["✅ cache", "❌ db"]),
			"🖥️ <b>nas</b>", formatting.bullets(["⏳ <b>plex</b>", "▫️ vpn"])))
		alone = dcb._batch_progress_text(targets[2:3], [])
		assert alone == dcb.host_label("h_nas") + i18n.get_text("updating", "plex"), alone
	finally:
		_restore_hosts()
	# With one host the machine is left out, as everywhere else. And of a long
	# one, what surrounds the one being updated.
	many = [(dcb.make_ref("h_local", f"{number:05d}"), f"c{number:03d}") for number in range(100)]
	for done in (0, 1, 50, 99):
		text = dcb._batch_progress_text(many, [True] * done)
		assert f"⏳ <b>c{done:03d}</b>" in text and text.count("<li>") == dcb.PROGRESS_SHOWN and "🖥️" not in text, text
		_assert_telegram_html(text, "progreso")
	assert i18n.get_text("info_more", 80) in dcb._batch_progress_text(many, []), "los que quedan por enseñar"


def test_a_selection_is_confirmed_and_updated_in_the_order_of_the_list():
	"""
	The selection is a set and has no order, the list is grouped by host. Going
	by the set sent the confirmation — and the updates — back and forth
	between machines.
	"""
	pairs = [[dcb.make_ref("h_local", c), n] for c, n in
				(("aaaaa", "jellyfin"), ("bbbbb", "plex"), ("ccccc", "sonarr"))]
	pairs += [[dcb.make_ref("h_nas", c), n] for c, n in (("ddddd", "nextcloud"), ("eeeee", "plex"))]
	selected = {ref for ref, _ in pairs}
	assert dcb.selected_in_order(pairs, selected) == [ref for ref, _ in pairs]
	assert dcb.selected_in_order(pairs, {pairs[3][0], pairs[0][0]}) == [pairs[0][0], pairs[3][0]]


def _update_ctx(name, chat, message, **extra):
	fields = {"call": MagicMock(id="q"), "comando": name, "chatId": chat, "messageId": message,
				"userId": 1, "multiAction": None, "hostId": "h_local", "containerId": None}
	fields.update(extra)
	return callback_registry.Context(**fields)


def test_a_double_tap_on_confirm_updates_once():
	"""The list was cleared only after the batch, so a second tap found it still there."""
	pairs = [[dcb.make_ref("h_local", "aaaaa"), "plex"]]
	batches = []
	original = (dcb.update_containers, dcb.find_container, dcb.update_available, dcb.send_message)
	found = MagicMock(host_id="h_local")
	plex = _container("plex", "running")
	plex.id = "aaaaa" + "0" * 59
	dcb.update_containers = lambda targets, **kw: batches.append(targets)
	dcb.find_container = lambda ref: (found, plex)
	dcb.update_available = lambda container, host_id: True
	sent = []
	dcb.send_message = lambda **kw: sent.append(kw.get("message"))
	try:
		dcb.save_update_data(5, 50, pairs, {pairs[0][0]})
		for _ in range(2):
			callbacks.cb_updateSelected(_update_ctx("updateSelected", 5, 51, originalMessageId="50"))
		assert len([b for b in batches if b]) == 1, batches
		assert sent == [i18n.get_text("update_list_expired")], sent
	finally:
		(dcb.update_containers, dcb.find_container, dcb.update_available, dcb.send_message) = original
		dcb.clear_update_data(5, 50)


def test_confirming_finds_a_container_recreated_since_the_list_was_sent():
	"""
	The list keeps IDs. Updated from outside the bot, a container comes back
	with another one, and was reported as not existing. Looked up by name,
	it is found; only what is really gone fails. Whether it has anything left
	to update is told by its image, in update_containers: told here by what
	the checks had noted, with those off everything was already up to date.
	"""
	pairs = [[dcb.make_ref("h_local", "aaaaa"), "plex"], [dcb.make_ref("h_local", "bbbbb"), "sonarr"],
				[dcb.make_ref("h_local", "ccccc"), "radarr"]]
	plex, sonarr = _container("plex", "running"), _container("sonarr", "running")
	plex.id, sonarr.id = "aaaaa" + "0" * 59, "zzzzz" + "0" * 59
	batches = []
	original = (dcb.update_containers, dcb.find_container, dcb.find_container_id_on_host, dcb.update_available)
	live = {dcb.make_ref("h_local", "aaaaa"): plex, dcb.make_ref("h_local", "zzzzz"): sonarr}
	dcb.update_containers = lambda targets, **kw: batches.append((targets, kw))
	dcb.find_container = lambda ref: (MagicMock(host_id="h_local"), live[ref]) if ref in live else (None, None)
	dcb.find_container_id_on_host = lambda host_id, name: "zzzzz" if name == "sonarr" else None
	dcb.update_available = lambda container, host_id: False
	try:
		dcb.save_update_data(7, 70, pairs, {ref for ref, _ in pairs})
		callbacks.cb_updateSelected(_update_ctx("updateSelected", 7, 71, originalMessageId="70"))
		assert batches == [([(pairs[0][0], "plex"), (dcb.make_ref("h_local", "zzzzz"), "sonarr")],
			{"missing": [("h_local", "radarr")]})], batches
	finally:
		(dcb.update_containers, dcb.find_container, dcb.find_container_id_on_host, dcb.update_available) = original
		dcb.clear_update_data(7, 70)


def test_confirming_does_not_update_another_container_that_shares_the_id_prefix():
	"""
	The list keeps five characters of each ID. With the listed container
	recreated since —Watchtower, compose up—, another whose ID starts the
	same was all the reference found, and confirming updated that one. It
	counts only with the listed name: the listed one is looked for by it,
	updated if it came back with another ID, and reported missing if not.
	"""
	ref = dcb.make_ref("h_local", "ff2e3")
	other, plex = _container("c1015", "running"), _container("plex", "running")
	other.id, plex.id = "ff2e3" + "1" * 59, "beef0" + "0" * 59
	live = {ref: other, dcb.make_ref("h_local", "beef0"): plex}
	batches = []
	original = (dcb.update_containers, dcb.find_container, dcb.find_container_id_on_host, dcb.update_available)
	dcb.update_containers = lambda targets, **kw: batches.append((targets, kw))
	dcb.find_container = lambda r: (MagicMock(host_id="h_local"), live[r]) if r in live else (None, None)
	dcb.update_available = lambda container, host_id: True
	try:
		for recreated, expected in ((False, ([], {"missing": [("h_local", "plex")]})),
									(True, ([(dcb.make_ref("h_local", "beef0"), "plex")], {"missing": []}))):
			batches.clear()
			dcb.find_container_id_on_host = lambda host_id, name: "beef0" if recreated and name == "plex" else None
			dcb.save_update_data(8, 80, [[ref, "plex"]], {ref})
			callbacks.cb_updateSelected(_update_ctx("updateSelected", 8, 81, originalMessageId="80"))
			assert batches == [expected], (recreated, batches)
	finally:
		(dcb.update_containers, dcb.find_container, dcb.find_container_id_on_host, dcb.update_available) = original
		dcb.clear_update_data(8, 80)


def test_an_update_list_that_expired_says_so():
	"""
	After a week, or an upgrade from 4.x, the list's data is gone. A tap
	repainted a keyboard with no containers and confirming updated nothing,
	silently; and the daemon will not announce those updates again.
	"""
	alerts, stripped, sent = [], [], []
	original = (dcb.answer_callback_quietly, dcb.edit_message_reply_markup, dcb.send_message,
				dcb.edit_message_reply_markup_sync)
	dcb.answer_callback_quietly = lambda call_id, text=None, show_alert=False: alerts.append((text, show_alert))
	dcb.edit_message_reply_markup = lambda chat, message, reply_markup=None: stripped.append((message, reply_markup))
	dcb.edit_message_reply_markup_sync = lambda *a, **k: None
	dcb.send_message = lambda **kw: sent.append(kw.get("message"))
	expired = i18n.get_text("update_list_expired")
	try:
		ref = dcb.make_ref("h_local", "aaaaa")
		callbacks.cb_toggleUpdate(_update_ctx("toggleUpdate", 6, 60, containerId=ref, containerName="plex"))
		callbacks.cb_toggleUpdateAll(_update_ctx("toggleUpdateAll", 6, 60))
		assert alerts == [(expired, True)] * 2, alerts
		assert stripped == [(60, None)] * 2, stripped
		dcb.confirm_update_selected(6, 60)
		callbacks.cb_updateSelected(_update_ctx("updateSelected", 6, 61, originalMessageId="60"))
		assert sent == [expired] * 2, sent

		# A container recreated since the list was sent: the dispatcher points
		# the press at the live one, and the toggle still finds its own entry.
		alerts.clear()
		old = dcb.make_ref("h_local", "aaaaa")
		dcb.save_update_data(6, 60, [[old, "plex"]], set())
		callbacks.cb_toggleUpdate(_update_ctx("toggleUpdate", 6, 60,
			containerId=dcb.make_ref("h_local", "zzzzz"), containerName="plex"))
		assert dcb.load_update_data(6, 60)[1] == {old}, dcb.load_update_data(6, 60)
		assert alerts == [(None, False)], alerts
	finally:
		(dcb.answer_callback_quietly, dcb.edit_message_reply_markup, dcb.send_message,
			dcb.edit_message_reply_markup_sync) = original
		dcb.clear_update_data(6, 60)


# ---------------------------------------------------------------------------
# Anonymous statistics
# ---------------------------------------------------------------------------

class _telemetry_state:
	"""
	Puts telemetry in a known state for one test and puts everything back.

	The harness storage is a temporary directory, not a volume, so without
	this telemetry would always read as switched off for lack of one.
	"""

	def __init__(self, persistent=True, on=True):
		self.wanted = (persistent, on)

	def __enter__(self):
		persistent, on = self.wanted
		self.saved = (store.is_persistent, store.get("bot.telemetry"), os.environ.pop("TELEMETRY", None))
		store.is_persistent = lambda: persistent
		store.set("bot.telemetry", on)
		dcb.telemetry_client.forget()
		return self

	def __exit__(self, *exc):
		is_persistent, on, variable = self.saved
		store.is_persistent = is_persistent
		store.set("bot.telemetry", on)
		if variable is not None:
			os.environ["TELEMETRY"] = variable
		else:
			os.environ.pop("TELEMETRY", None)
		dcb.telemetry_client.forget()


def test_a_ping_answered_with_something_other_than_an_object_counts_as_sent():
	"""
	A 200 with a list or a proxy's page raised on answer.get() after the POST
	had gone through, so the counters stayed pending and went out again.
	"""
	import tempfile
	import telemetry
	import urllib.request

	class Answer:
		def __init__(self, body):
			self.body = body
		def __enter__(self):
			return self
		def __exit__(self, *exc):
			return False
		def read(self):
			return self.body

	original = urllib.request.urlopen
	try:
		for body in (b"[]", b'"ok"', b"42"):
			client = telemetry.Telemetry("p", "1", os.path.join(tempfile.mkdtemp(), "t.json"))
			client.count("cmd_list")
			urllib.request.urlopen = lambda request, timeout=None, _b=body: Answer(_b)
			assert client._send(1000) is True, body
			assert client.preview()["usage"] == {}, (body, client.preview())
	finally:
		urllib.request.urlopen = original


def test_telemetry_needs_a_volume_and_the_setting():
	assert SEEDED["telemetry"] is True, "activadas por defecto"
	with _telemetry_state(persistent=True, on=True):
		assert dcb.telemetry_on()
		store.set("bot.telemetry", False)
		assert not dcb.telemetry_on()
	# Without a volume a setting turned off would come back on every recreate.
	with _telemetry_state(persistent=False, on=True):
		assert dcb.telemetry_forced_off() == "volume" and not dcb.telemetry_on()


def test_there_is_no_statistics_notice_to_accept():
	"""On by default and explained in the README, without a message asking first."""
	assert not hasattr(dcb, "build_telemetry_notice_markup")
	assert "telemetry_notice_shown" not in store.STATE_DEFAULTS
	for code in ("es", "en"):
		assert "telemetry_notice" not in i18n.load_locale(code)


def test_the_environment_can_only_turn_telemetry_off():
	with _telemetry_state():
		os.environ["TELEMETRY"] = "false"
		assert dcb.telemetry_forced_off() == "TELEMETRY" and not dcb.telemetry_on()
		# Any other spelling is off too: whoever wrote the variable wanted it off.
		os.environ["TELEMETRY"] = "0"
		assert dcb.telemetry_forced_off() == "TELEMETRY"
		# Only off: TELEMETRY=true does not override a setting that is off.
		os.environ["TELEMETRY"] = "true"
		assert dcb.telemetry_forced_off() is None and dcb.telemetry_on()
		store.set("bot.telemetry", False)
		assert not dcb.telemetry_on()


def test_nothing_is_counted_with_the_setting_off():
	with _telemetry_state(on=False):
		dcb.count_usage("cmd_list")
		assert dcb.telemetry_client.preview()["usage"] == {}
		store.set("bot.telemetry", True)
		dcb.count_usage("cmd_list")
		dcb.count_usage("cmd_list")
		assert dcb.telemetry_client.preview()["usage"] == {"cmd_list": 2}


def test_a_press_counts_the_button_and_never_its_arguments():
	"""The arguments name containers, which is exactly what must not leave."""
	saved = (dcb.send_message, dcb.edit_message_text, dcb.delete_message)
	with _telemetry_state():
		harness.quiet(dcb)
		try:
			press = MagicMock()
			press.data, press.id = "settingsHost|h_nas", "q1"
			press.from_user.id = int(str(dcb.TELEGRAM_ADMIN).split(",")[0])
			press.message.id = press.message.message_id = 2
			press.message.chat.id, press.message.chat.type = press.from_user.id, "private"
			dcb.button_controller(press)
		finally:
			dcb.send_message, dcb.edit_message_text, dcb.delete_message = saved
		usage = dcb.telemetry_client.preview()["usage"]
		assert usage == {"btn_settingsHost": 1}, usage


def test_the_snapshot_never_carries_names_or_addresses():
	_with_hosts([dict(HOST_FIXTURE[0], alias="casa-de-pepe"),
				{"id": "h_x", "alias": "servidor-secreto", "url": "ssh://pepe@10.0.0.7", "paused": True}],
				unreachable=())
	try:
		store.set("bot.notification_channel", "-100555")
		metrics = dcb.collect_telemetry_metrics()
	finally:
		store.set("bot.notification_channel", "")
		_restore_hosts()

	sent = json.dumps(metrics)
	for secret in ("casa-de-pepe", "servidor-secreto", "pepe", "10.0.0.7", "-100555",
					str(dcb.TELEGRAM_ADMIN), "docker.sock"):
		assert secret not in sent, secret
	assert metrics["hosts"] == 2 and metrics["hosts_paused"] == 1 and metrics["hosts_ssh"] == 1
	assert metrics["notification_channel"] is True
	# Only numbers, yes/no and the three closed lists the manifest declares.
	for key, value in metrics.items():
		if isinstance(value, str):
			assert key in ("language", "containers", "check_update_mode"), key


def test_the_snapshot_says_which_way_the_checks_go_and_never_the_times():
	"""
	At fixed times the interval is a number kept from before that nothing uses:
	sent, it counted as somebody checking every so many hours.
	"""
	try:
		_use_interval()
		metrics = dcb.collect_telemetry_metrics()
		assert metrics["check_update_mode"] == "interval" and metrics["check_update_every_hours"] == 4

		_use_times(["30 4 * * *", "0 4 * * 1-5"])
		metrics = dcb.collect_telemetry_metrics()
		assert metrics["check_update_mode"] == "times"
		assert "check_update_every_hours" not in metrics
		sent = json.dumps(metrics)
		assert "30 4" not in sent and "1-5" not in sent and "04:30" not in sent, sent
	finally:
		_use_interval()


def test_containers_are_counted_in_ranges():
	assert [dcb._containers_bucket(n) for n in (0, 1, 5, 6, 25, 26, 100, 101, 5000)] == \
		["0", "1-5", "1-5", "6-10", "11-25", "26-50", "51-100", "101+", "101+"]


def test_turning_telemetry_off_forgets_the_installation():
	with _telemetry_state():
		dcb.telemetry_client._state["install_id"] = "3f0c8f7e-5b1a-4b8e-9d57-2a9e0c1d4b6f"
		dcb.count_usage("cmd_list")
		dcb.disable_telemetry()
		assert store.get("bot.telemetry") is False
		preview = dcb.telemetry_client.preview()
		assert preview["install_id"] is None and preview["usage"] == {}


def test_the_statistics_screen_hides_the_switch_when_it_would_do_nothing():
	with _telemetry_state():
		assert "settingsTelemetry" in harness.keyboard_callbacks(dcb.build_settings()[1])
		text, markup = dcb.build_settings_telemetry()
		callbacks = harness.keyboard_callbacks(markup)
		assert "settingsToggle|telemetry" in callbacks and "telemetryShow" in callbacks
		assert callbacks[-2:] == ["settings", "cerrar"]
		assert 'href="https://stats.dgongut.com/docker-controller-bot"' in text
	with _telemetry_state(persistent=False):
		text, markup = dcb.build_settings_telemetry()
		assert "settingsToggle|telemetry" not in harness.keyboard_callbacks(markup)
		assert "🔒" in text


def test_the_preview_fits_in_one_message():
	with _telemetry_state():
		for index in range(300):
			dcb.telemetry_client.count(f"btn_someVeryLongCallbackName{index}", index + 1)
		text, _ = dcb.build_telemetry_preview()
		assert len(text) < 4096, len(text)
		assert "275" in text, "dice cuántos contadores no caben"


def test_a_long_update_list_is_paginated():
	"""
	Telegram refuses a keyboard of more than about a hundred buttons, and the
	message with it: a big release day across a dozen hosts lost the whole
	announcement. Past a page the list is shown a page at a time; the selection
	and "update all" still cover all of it, and a short list is untouched.
	"""
	size = dcb.UPDATE_KEYBOARD_PAGE_SIZE
	pairs = [[dcb.make_ref("h_00", f"{n:05x}"), f"servicio-{n:03d}"] for n in range(size + 32)]

	def buttons(markup):
		return [b for row in markup.keyboard for b in row if b.callback_data]

	def toggles(markup):
		return [b for b in buttons(markup) if b.callback_data.startswith("toggleUpdate|")]

	short = dcb.build_generic_keyboard(pairs[:size], set(), None, "Update")
	assert len(toggles(short)) == size
	assert not [b for b in buttons(short) if b.callback_data.startswith("pageUpdate|")]

	first = dcb.build_generic_keyboard(pairs, set(), None, "Update")
	assert len(buttons(first)) < 100, len(buttons(first))
	assert len(toggles(first)) == size
	assert [b.text for b in first.keyboard[-3]] == ["1/2", "▶️"], first.keyboard[-3]
	assert first.keyboard[-2][0].callback_data == "toggleUpdateAll"

	second = dcb.build_generic_keyboard(pairs, {pairs[0][0]}, None, "Update", page=1)
	assert len(toggles(second)) == 32
	assert [b.text for b in second.keyboard[-3]] == ["◀️", "2/2"], second.keyboard[-3]
	# Something selected on another page still offers to confirm it.
	assert second.keyboard[-2][0].callback_data == f"updateTicked|{dcb.ticked_code({pairs[0][0]})}"
	# A page that no longer exists shows the last one rather than nothing.
	assert len(toggles(dcb.build_generic_keyboard(pairs, set(), None, "Update", page=9))) == 32

	painted = []
	original = (dcb.edit_message_reply_markup_sync, dcb.answer_callback_quietly)
	dcb.edit_message_reply_markup_sync = lambda chat, message, reply_markup=None: painted.append(reply_markup)
	dcb.answer_callback_quietly = lambda *a, **k: None
	try:
		dcb.save_update_data(8, 80, pairs, set())
		callbacks.cb_pageUpdate(_update_ctx("pageUpdate", 8, 80, value="1"))
		assert len(toggles(painted[-1])) == 32
		# Toggling on the second page keeps the second page on screen...
		last = pairs[-1]
		callbacks.cb_toggleUpdate(_update_ctx("toggleUpdate", 8, 80, containerId=last[0], containerName=last[1]))
		assert len(toggles(painted[-1])) == 32
		assert dcb.load_update_data(8, 80)[1] == {last[0]}
		# ...and so does selecting everything, which selects every page.
		callbacks.cb_toggleUpdateAll(_update_ctx("toggleUpdateAll", 8, 80))
		assert len(toggles(painted[-1])) == 32
		assert dcb.load_update_data(8, 80)[1] == {ref for ref, _ in pairs}
	finally:
		dcb.edit_message_reply_markup_sync, dcb.answer_callback_quietly = original
		dcb.clear_update_data(8, 80)

	# Across hosts the page is of the text, where its containers are.
	spread = [[dcb.make_ref(f"h_{n % 12:02d}", f"{n:05x}"), f"servicio-{n:03d}"] for n in range(size + 32)]
	for page, listed in ((0, size), (1, 32)):
		text, markup = dcb.update_list_screen(spread, set(), page=page)
		assert text.count("toggleUpdate|") == listed and text.count("confirmUpdate|") == listed, page
		assert text.startswith(i18n.get_text("available_updates", size + 32)), text[:80]
		_assert_telegram_html(text, f"página {page}")


def test_a_long_confirmation_keeps_its_bold_across_the_cut():
	names = "\n".join(f"· <b>servicio-{n:03d}</b> · nas" for n in range(150))
	pieces = dcb.split_for_telegram(i18n.get_text("confirm_update_all", names))
	assert len(pieces) > 1
	for piece in pieces:
		assert len(piece) <= dcb.MESSAGE_SPLIT_BUDGET
		assert piece.count("<b>") == piece.count("</b>"), piece


def test_a_host_list_has_a_way_back_to_the_choice_of_host():
	"""
	Tapping the wrong host meant cancelling and typing the command again. With
	several hosts the list offers going back, next to cancel; with one there is
	no choice to go back to, and the menu reads as it always did.
	"""
	containers = [_container("nginx", "exited"), _container("plex", "exited")]
	original = (dcb.DockerManager.list_containers, dcb.edit_message_text)
	dcb.DockerManager.list_containers = lambda self, comando="": containers
	edits = []
	dcb.edit_message_text = lambda text, chat_id, message_id, reply_markup=None, **_: edits.append((text, reply_markup))
	try:
		_with_hosts([HOST_FIXTURE[0]], unreachable=())
		_text, markup, _ = dcb.picker_screen(containers, "Run", host_id="h_local")
		assert not [c for c in harness.keyboard_callbacks(markup) if c.startswith("pickHosts|")]
		_restore_hosts()

		_with_hosts(HOST_FIXTURE, unreachable=())
		# Reached by choosing a host: the list offers going back...
		callbacks.cb_pickHost(_update_ctx("pickHost", 5, 50, action="Run", value="h_nas"))
		last_row = [b.callback_data for b in edits[-1][1].keyboard[-1]]
		assert last_row == ["pickHosts|Run", "cerrar"], last_row
		# ...and keeps it when rebuilt, after a project or an action.
		_text, markup = dcb.build_back_to_level1_keyboard("Run", 5, 50, host_id="h_nas")
		assert [b.callback_data for b in markup.keyboard[-1]] == ["pickHosts|Run", "cerrar"]
		# A list for which the choice of host was skipped has nothing to go back to.
		_text, markup = dcb.build_back_to_level1_keyboard("Run", 5, 51, host_id="h_nas")
		assert [b.callback_data for b in markup.keyboard[-1]] == ["cerrar"]

		callbacks.cb_pickHosts(_update_ctx("pickHosts", 5, 50, action="Run"))
		text, hosts = edits[-1]
		assert text == dcb.host_question("Run"), text
		assert harness.keyboard_callbacks(hosts) == ["pickHost|Run|h_local", "pickHost|Run|h_nas", "cerrar"]
	finally:
		dcb.DockerManager.list_containers, dcb.edit_message_text = original
		dcb.delete_cache_item(dcb.host_level_key(5, 50))
		_restore_hosts()


def test_the_queue_says_when_everything_queued_has_gone_out():
	"""What a stop waits for: the messages, not a fixed sleep."""
	import message_queue as mq

	queue = mq.MessageQueue(delay_between_messages=0)
	try:
		sent = []
		queue.add_message(lambda: (time.sleep(0.3), sent.append(1)))
		assert queue.drain(5), "no se ha vaciado"
		assert sent == [1], sent
		assert queue.drain(0), "vacía tiene que estar vacía al instante"

		queue.add_message(lambda: time.sleep(1))
		assert not queue.drain(0.1), "ha dicho que se vació con un mensaje en marcha"
	finally:
		queue.shutdown()


def test_a_stop_signal_lets_an_update_finish_and_the_messages_go_out_first():
	"""
	Python as a container's first process ignores SIGTERM unless something
	handles it, so `docker stop` waited out the grace period and killed the
	bot. Now it stops at once, but not halfway through updating something
	else, which would leave `<name>_old` behind, and not before the last
	message reaches Telegram.
	"""
	import signal
	import threading
	import docker_update
	import message_queue as mq

	original_queue = dcb.message_queue
	dcb.message_queue = mq.MessageQueue(delay_between_messages=0)
	dcb._stopping = False
	order = []
	docker_update._start_updating("c" * 64)

	def finish_update():
		time.sleep(0.4)
		order.append("update")
		docker_update._done_updating("c" * 64)

	try:
		dcb.message_queue.add_message(lambda: order.append("message"))
		threading.Thread(target=finish_update, daemon=True).start()
		started = time.monotonic()
		try:
			dcb._stop_on_signal(signal.SIGTERM, None)
			raise AssertionError("no ha salido")
		except SystemExit as stop:
			assert stop.code == 0, stop.code
		assert time.monotonic() - started >= 0.4, "no ha esperado a la actualización"
		assert order == ["message", "update"], order
		assert docker_update.updates_in_progress() == 0
		# A second signal while stopping does not start it all over again.
		dcb._stop_on_signal(signal.SIGTERM, None)
	finally:
		docker_update._done_updating("c" * 64)
		dcb.message_queue.shutdown()
		dcb.message_queue = original_queue
		dcb._stopping = False


def test_a_typed_question_asks_for_a_reply_where_loose_text_does_not_arrive():
	"""
	With BotFather's privacy mode on and the bot not an administrator, a group
	only delivers it commands, buttons and replies to its own messages. A host
	URL typed as a plain message was lost without a trace, and the person was
	left waiting for an answer to something the bot never saw.
	"""
	statuses, asked = {}, []

	def member(chat_id, user_id):
		asked.append(chat_id)
		if chat_id not in statuses:
			raise Exception("chat not found")
		return MagicMock(status=statuses[chat_id])

	original = (dcb._bot_identity, dcb.bot.get_chat_member, dict(dcb._reads_group_text))
	dcb._bot_identity = MagicMock(id=999, can_read_all_group_messages=False)
	dcb.bot.get_chat_member = member
	dcb._reads_group_text.clear()
	hint = i18n.get_text("reply_to_answer")
	try:
		# A private chat always gets the text, and nobody is asked.
		assert dcb.reads_loose_text(12345) and asked == []

		statuses.update({-100: "member", -200: "administrator", -300: "creator"})
		assert not dcb.reads_loose_text(-100)
		assert dcb.reads_loose_text(-200) and dcb.reads_loose_text(-300)
		# Remembered for a while: a question is not a round trip to Telegram.
		assert not dcb.reads_loose_text(-100)
		assert asked.count(-100) == 1, asked

		# Not knowing leaves the question as it was.
		assert dcb.reads_loose_text(-400)

		# Privacy mode off: everything arrives, admin or not.
		dcb._reads_group_text.clear()
		dcb._bot_identity = MagicMock(id=999, can_read_all_group_messages=True)
		assert dcb.reads_loose_text(-100)
		dcb._bot_identity = MagicMock(id=999, can_read_all_group_messages=False)
		dcb._reads_group_text.clear()

		dcb.set_reply_context(-100)
		assert dcb.typed_prompt("settings_host_ask").endswith(hint)
		assert dcb.typed_prompt("prompt_enter_command", "nginx").endswith(hint)
		dcb.set_reply_context(-200)
		assert hint not in dcb.typed_prompt("settings_host_ask")
		dcb.set_reply_context(12345)
		assert dcb.typed_prompt("settings_host_ask") == i18n.get_text("settings_host_ask")

		# And the settings question goes out with it, and with a way back and out.
		sent = []
		original_send = (dcb.send_message, dcb.save_text_input_state)
		dcb.send_message = lambda **kw: sent.append(kw) or MagicMock(message_id=7)
		dcb.save_text_input_state = lambda *a, **k: None
		try:
			dcb.set_reply_context(-100)
			dcb.ask_text_input(1, "host_add", "settings_host_ask", back_to="hosts")
		finally:
			dcb.send_message, dcb.save_text_input_state = original_send
		assert sent[0]["message"].endswith(hint), sent
		assert harness.keyboard_callbacks(sent[0]["reply_markup"]) == ["cancelTextInput", "cerrar"]
	finally:
		dcb.clear_reply_context()
		dcb._bot_identity, dcb.bot.get_chat_member = original[0], original[1]
		dcb._reads_group_text.clear()
		dcb._reads_group_text.update(original[2])


def test_every_question_answered_by_typing_goes_through_typed_prompt():
	"""
	The note only helps where it is added, and the flows that ask for typed
	text are spread over two files: a new one built with get_text would drop it
	without anything failing.
	"""
	typed = ("schedule_ask_name", "schedule_ask_cron", "schedule_ask_minutes",
			"schedule_ask_command", "prompt_enter_command", "ports_ask_port")
	for filename in ("core.py", "callbacks.py", "schedules.py"):
		source = io.open(os.path.join(harness.SRC, filename), encoding="utf-8").read()
		for key in typed:
			assert not re.search(r"get_text\(\s*['\"]" + key + r"['\"]", source), (filename, key)


def test_a_log_line_is_written_in_one_go():
	"""
	print() writes the text and the newline separately, and two threads logging
	at once came out as one line glued to the next and an empty one after them:
	"starting event listener...2026-10-15 19:24:46 - DEBUG: Event monitor..."
	"""
	import logger
	writes = []
	original = sys.stdout
	sys.stdout = MagicMock(write=lambda text: writes.append(text))
	try:
		logger.debug("uno")
		logger.warning("dos")
		logger.error("tres")
	finally:
		sys.stdout = original
	assert len(writes) == 3, writes
	for text, level in zip(writes, ("DEBUG", "WARNING", "ERROR")):
		assert text.endswith("\n") and text.count("\n") == 1 and f" - {level}: " in text, text


def test_a_host_that_will_not_add_leaves_a_line_in_the_log():
	"""
	The refusal went to the chat and nowhere else, so the /logfile sent to ask
	for help showed nothing about the host that would not add.
	"""
	import host_registry
	logged = []
	original = (dcb.debug, host_registry.add_host)
	dcb.debug = lambda text: logged.append(text)
	try:
		host_registry.add_host = lambda alias, url: (_ for _ in ()).throw(
			host_registry.HostUnavailable("h_x", "connection refused"))
		assert not dcb.apply_settings_text_value("host_add", "nas tcp://10.0.0.5:2375")[1]
		host_registry.add_host = lambda alias, url: (_ for _ in ()).throw(host_registry.HostRejected("duplicate"))
		assert not dcb.apply_settings_text_value("host_add", "nas tcp://10.0.0.5:2375")[1]
		assert not dcb.apply_settings_text_value("host_add", "   ")[1]
	finally:
		dcb.debug, host_registry.add_host = original
	assert any("tcp://10.0.0.5:2375" in line and "connection refused" in line for line in logged), logged
	assert any("tcp://10.0.0.5:2375" in line and "duplicate" in line for line in logged), logged
	assert len(logged) == 3, logged


def test_a_remote_host_that_stops_answering_is_announced_and_so_is_its_return():
	"""
	A machine that went down took its notifications with it and nothing said
	so: its event stream only wrote to the log. Two minutes first, so a Docker
	restart or a blip in the network is not news; and its return only when its
	fall was told.
	"""
	_with_hosts(HOST_FIXTURE, unreachable=())
	sent = []
	original = (dcb.send_message_to_notification_channel, dcb.is_muted)
	dcb.send_message_to_notification_channel = lambda message=None, **kw: sent.append(message)
	muted = [False]
	dcb.is_muted = lambda: muted[0]
	try:
		availability = dcb.HostAvailability()
		# Since when, which the app of whoever reads it turns into how long ago.
		since = lambda at, minutes: formatting.time_ago(at, i18n.get_text("info_ago", i18n.get_text("info_minutes", minutes)))
		down = {"h_nas": (False, "connection refused")}
		up = {"h_nas": (True, "")}

		availability.update(down, now=1000)
		availability.update(down, now=1090)
		assert sent == [], "avisó antes de los dos minutos"
		availability.update(down, now=1120)
		assert sent == [i18n.get_text("host_down", "nas", since(1000, 2), "connection refused")], sent
		availability.update(down, now=1150)
		assert len(sent) == 1, "lo repitió"

		availability.update(up, now=1000 + 7800)
		assert sent[1] == i18n.get_text("host_back", "nas", i18n.get_text("info_hours", 2)), sent

		# A blip shorter than the threshold says nothing, either way.
		sent.clear()
		availability.update(down, now=20000)
		availability.update(up, now=20060)
		assert sent == [], sent

		# Muted: the fall waits for the mute to end, if it is still down then,
		# and so does a return that comes while muted.
		availability.update(down, now=30000)
		muted[0] = True
		availability.update(down, now=30200)
		assert sent == [], sent
		muted[0] = False
		availability.update(down, now=30230)
		assert sent == [i18n.get_text("host_down", "nas", since(30000, 3), "connection refused")], sent
		muted[0] = True
		availability.update(up, now=30600)
		assert len(sent) == 1, sent
		muted[0] = False
		availability.update(up, now=31000)
		assert sent[1] == i18n.get_text("host_back", "nas", i18n.get_text("info_minutes", 10)), sent

		# Paused or removed while down: forgotten without a word.
		sent.clear()
		availability.update(down, now=40000)
		availability.update(down, now=40200)
		assert len(sent) == 1
		availability.update({}, now=40230)
		availability.update(up, now=40260)
		assert len(sent) == 1, sent

		# What reason Docker gave is shown as text, never as markup.
		sent.clear()
		availability.update({"h_nas": (False, "<b>no</b>")}, now=50000)
		availability.update({"h_nas": (False, "<b>no</b>")}, now=50200)
		assert "&lt;b&gt;no&lt;/b&gt;" in sent[0], sent

		# And the bot's own "no answer in 5s" goes in the user's language,
		# while the log keeps reading it in English.
		import host_registry
		availability.update(up, now=50300)
		sent.clear()
		silent = host_registry.NoAnswer(5)
		assert str(silent) == "no answer in 5s"
		availability.update({"h_nas": (False, silent)}, now=60000)
		availability.update({"h_nas": (False, silent)}, now=60200)
		assert sent == [i18n.get_text("host_down", "nas", since(60000, 3),
										i18n.get_text("host_no_answer", 5))], sent
	finally:
		dcb.send_message_to_notification_channel, dcb.is_muted = original
		_restore_hosts()


def test_only_remote_hosts_that_are_not_paused_are_watched():
	"""
	The local socket is the daemon the bot runs on: without live-restore a
	daemon that stops takes the bot with it, and with it a restart is seconds.
	"""
	watched = dcb.HostAvailability.watched
	assert not watched({"id": "h_local", "url": "unix:///var/run/docker.sock"})
	assert not watched({"id": "h_local"})
	assert watched({"id": "h_nas", "url": "tcp://nas:2375"})
	assert watched({"id": "h_pi", "url": "ssh://pi@pi"})
	assert not watched({"id": "h_pi", "url": "ssh://pi@pi", "paused": True})


def test_the_supervisor_feeds_the_availability_and_wakes_a_monitor_whose_host_is_back():
	"""
	After a long outage a monitor waits up to five minutes before trying again,
	and the host's notifications would come that much after the news that it
	is back.
	"""
	import host_registry
	_with_hosts(HOST_FIXTURE, unreachable=())
	original = host_registry.status_snapshot
	host_registry.status_snapshot = lambda entries=None, **kw: {e["id"]: (True, "") for e in entries}
	try:
		supervisor = dcb.EventMonitorSupervisor()
		fed = []
		supervisor.availability = MagicMock(update=lambda statuses: fed.append(statuses))
		waiting, listening = MagicMock(host_id="h_nas", listening=False), MagicMock(host_id="h_local", listening=True)
		supervisor._check_hosts([waiting, listening])
		waiting.retry_now.assert_called_once()
		listening.retry_now.assert_not_called()
		listening.reset_stream.assert_not_called()
		# Only the remote host is handed over.
		assert fed == [{"h_nas": (True, "")}], fed

		host_registry.status_snapshot = lambda entries=None, **kw: {e["id"]: (False, "down") for e in entries}
		supervisor._check_hosts([listening])
		listening.reset_stream.assert_called_once()
	finally:
		host_registry.status_snapshot = original
		_restore_hosts()


def test_a_monitor_told_to_retry_stops_waiting():
	"""The loop waits out its backoff unless the host is known to be back."""
	import host_registry
	_with_hosts(HOST_FIXTURE, unreachable=())
	monitor = dcb.DockerEventMonitor("h_nas")
	attempts = []

	def connecting():
		attempts.append(time.time())
		raise Exception("connection refused")

	monitor.detectar_eventos_contenedores = connecting
	original_drop = host_registry.drop
	host_registry.drop = lambda host_id: None
	try:
		monitor.demonio_event()
		deadline = time.time() + 2
		while not attempts and time.time() < deadline:
			time.sleep(0.01)
		assert len(attempts) == 1, attempts
		time.sleep(0.3)
		assert len(attempts) == 1, "no esperó el backoff"
		monitor.retry_now()
		deadline = time.time() + 2
		while len(attempts) < 2 and time.time() < deadline:
			time.sleep(0.01)
		assert len(attempts) == 2, "siguió esperando con el host de vuelta"
	finally:
		monitor.stop()
		monitor.thread.join(2)
		host_registry.drop = original_drop
		_restore_hosts()
	assert not monitor.thread.is_alive()


# ---------------------------------------------------------------------------
# Lo que arregla la revisión de la 5.1.1
# ---------------------------------------------------------------------------

def test_a_pending_question_is_answered_only_where_and_while_it_was_asked():
	"""A loose message, days later and in another chat, used to answer it."""
	state = {"asked_in": "555", "asked_at": time.time()}
	assert dcb.answerable(state, 555) is state
	assert dcb.answerable(state, 666) is None, "otro chat"
	stale = dict(state, asked_at=time.time() - dcb.PENDING_ANSWER_SECONDS - 1)
	assert dcb.answerable(stale, 555) is None, "caducada"
	assert dcb.answerable({"field": "x"}, 555) is None, "sin sello, de antes de esta versión"


def test_a_project_stop_restart_or_delete_leaves_the_bot_alone():
	"""It went through every container of the project, the bot's own included."""
	_with_hosts([HOST_FIXTURE[0]], unreachable=())
	me = _container("docker-controller-bot", "running")
	me.id = "1" * 64
	web = _container("web", "running")
	undo = _pretend_to_be(me)
	project = MagicMock(containers=[me, web])
	owner = dcb.manager("h_local")
	original = (owner.get_project_info, dcb.send_message)
	owner.get_project_info = lambda name: project
	sent = []
	dcb.send_message = lambda **kw: sent.append(kw.get("message", "")) or MagicMock()
	store.set_container_update_mode("h_local", "web", "auto")
	try:
		rest, own = dcb.without_the_bot("h_local", [me, web])
		assert rest == [web] and own == [me]
		dcb.delete_compose_project("homelab", "h_local")
		me.remove.assert_not_called()
		web.remove.assert_called_once_with(force=True)
		assert any("docker-controller-bot" in text for text in sent), sent
		# Deleted from the bot, what the bot kept about it goes with it.
		assert store.container_update_mode("h_local", "web") is None
	finally:
		owner.get_project_info, dcb.send_message = original
		store.forget_host_containers("h_local")
		undo()
		_restore_hosts()


def test_a_typed_exec_says_it_is_still_running_instead_of_holding_the_worker():
	"""The SDK reads an exec with no time limit, so a ping without -c held a worker for good."""
	release = threading.Event()
	sent = []
	owner = MagicMock()
	owner.execute_command = lambda **kw: release.wait(5) and ("pong", 0)
	original = (dcb.manager_for, dcb.send_message, dcb.EXEC_WAIT_SECONDS)
	dcb.manager_for = lambda ref: owner
	dcb.send_message = lambda **kw: sent.append(kw.get("message", "")) or MagicMock()
	dcb.EXEC_WAIT_SECONDS = 0.2
	try:
		started = time.monotonic()
		dcb.execute_command("h_local:abc12", "web", "ping 8.8.8.8")
		assert time.monotonic() - started < 2, "el handler tiene que quedar libre"
		assert any(i18n.get_text("exec_still_running", "web") in text for text in sent), sent
		release.set()
		for _ in range(50):
			if any("pong" in text for text in sent):
				break
			time.sleep(0.05)
		assert any("pong" in text for text in sent), "el resultado llega al terminar"
	finally:
		release.set()
		dcb.manager_for, dcb.send_message, dcb.EXEC_WAIT_SECONDS = original


def test_a_scheduled_exec_does_not_wait_for_the_command():
	"""Run in the scheduler's thread, a long one made it skip the minutes after it."""
	release = threading.Event()
	owner = MagicMock()
	owner.execute_command = lambda **kw: release.wait(5) and ("ok", 0)
	original = (dcb.manager_for, dcb.send_message)
	dcb.manager_for = lambda ref: owner
	dcb.send_message = lambda **kw: MagicMock()
	try:
		started = time.monotonic()
		dcb.execute_command("h_local:abc12", "db", "pg_dumpall", False, wait=False)
		assert time.monotonic() - started < 0.5
	finally:
		release.set()
		dcb.manager_for, dcb.send_message = original


def test_long_exec_output_goes_as_a_file():
	"""In messages, 5 MB of output was some 1500 of them, with the queue blocked behind."""
	sent, documents = [], []
	original = (dcb.send_message, dcb.send_document)
	dcb.send_message = lambda **kw: sent.append(kw.get("message", "")) or MagicMock()
	dcb.send_document = lambda **kw: documents.append(kw) or MagicMock()
	try:
		dcb._send_exec_result("h_local:abc12", "web", "cat big.log", ("x" * 20000, 0))
		assert len(sent) == 1 and len(documents) == 1, (len(sent), len(documents))
		dcb._send_exec_result("h_local:abc12", "web", "false", None)
		assert i18n.get_text("error_executing_command_container", "false", "web") in sent[-1]
	finally:
		dcb.send_message, dcb.send_document = original


def test_an_exec_set_to_failures_only_speaks_when_there_is_something_to_say():
	"""
	A check run every few minutes that prints nothing when all is well sent a
	"ran correctly" each time. In that mode a clean, silent run says nothing;
	a failure or any output still does, and a failure without output no
	longer reads as "ran correctly".
	"""
	sent, documents = [], []
	original = (dcb.send_message, dcb.send_document)
	dcb.send_message = lambda **kw: sent.append(kw.get("message", "")) or MagicMock()
	dcb.send_document = lambda **kw: documents.append(kw) or MagicMock()
	ok = i18n.get_text("command_executed_without_output")
	try:
		for quiet in (("", 0), ("  \n", 0), ("", None)):
			dcb._send_exec_result("h_local:abc12", "web", "check.sh", quiet, only_failures=True)
		assert sent == [], sent

		dcb._send_exec_result("h_local:abc12", "web", "check.sh", ("", 1), only_failures=True)
		assert ok not in sent[-1] and i18n.get_text("exec_no_output") in sent[-1], sent[-1]
		assert i18n.get_text("exec_exit_code", "1") in sent[-1], sent[-1]

		dcb._send_exec_result("h_local:abc12", "web", "check.sh", ("disco al 95%", 0), only_failures=True)
		assert "disco al 95%" in sent[-1] and i18n.get_text("exec_exit_code", "0") not in sent[-1], sent[-1]

		dcb._send_exec_result("h_local:abc12", "web", "check.sh", None, only_failures=True)
		assert i18n.get_text("error_executing_command_container", "check.sh", "web") in sent[-1]

		# A typed /exec says how it ended, and a failure with its code.
		sent.clear()
		dcb._send_exec_result("h_local:abc12", "web", "true", ("", 0))
		dcb._send_exec_result("h_local:abc12", "web", "grep x f", ("grep: f: No such file", 2))
		assert ok in sent[0] and i18n.get_text("exec_exit_code", "0") not in sent[0], sent[0]
		assert i18n.get_text("exec_exit_code", "2") in sent[1], sent[1]
		assert documents == []
	finally:
		dcb.send_message, dcb.send_document = original


def test_the_manager_hands_back_what_the_command_printed_and_how_it_ended():
	"""The exit code was read only to spot a missing shell, then thrown away."""
	manager = dcb.DockerManager("h_local")
	manager.client = MagicMock()
	container = manager.client.containers.get.return_value
	container.exec_run.return_value = MagicMock(exit_code=3, output=b"")
	assert manager.execute_command("abc", "web", "exit 3") == ("", 3)
	container.exec_run.return_value = MagicMock(exit_code=0, output=b"caf\xe9")
	assert manager.execute_command("abc", "web", "cat f") == ("caf\ufffd", 0)


def test_a_scheduled_exec_hands_its_setting_to_the_result():
	"""The scheduler passes the stored value; the result decides from it."""
	results = []
	owner = MagicMock()
	owner.execute_command = lambda **kw: ("", 0)
	original = (dcb.manager_for, dcb._send_exec_result)
	dcb.manager_for = lambda ref: owner
	dcb._send_exec_result = lambda *a, **kw: results.append(kw.get("only_failures"))
	try:
		for mode in (True, dcb.SHOW_OUTPUT_FAILURES, False):
			dcb.execute_command("h_local:abc12", "db", "check.sh", mode, wait=False)
		deadline = time.time() + 5
		while len(results) < 2 and time.time() < deadline:
			time.sleep(0.01)
		time.sleep(0.1)
		assert sorted(results) == [False, True], results
	finally:
		dcb.manager_for, dcb._send_exec_result = original


def test_the_build_cache_is_one_more_thing_to_prune():
	"""
	Pruning images leaves the build cache where it was: it is not images, and
	on a machine that builds its own it is the larger of the two. All of it,
	through the slow client like the rest, from the button and from a
	scheduled task.
	"""
	import host_registry
	import schedule_manager
	_with_hosts([HOST_FIXTURE[0]], unreachable=())
	owner = dcb.DockerManager("h_local")
	owner.client = MagicMock()
	slow = MagicMock()
	original_slow, original_send = host_registry.slow_client, dcb.send_message
	host_registry.slow_client = lambda host_id: slow
	try:
		slow.api.prune_builds.return_value = {"CachesDeleted": ["abc"], "SpaceReclaimed": 2048}
		message, details, cleaned = owner.prune_builds()
		slow.api.prune_builds.assert_called_once_with(all=True)
		owner.client.api.prune_builds.assert_not_called()
		assert cleaned and "abc" in details, details
		assert message == i18n.get_text("prune_builds", dcb.sizeof_fmt(2048)), message

		# A machine that only pulls images has none: nothing removed, no error.
		slow.api.prune_builds.return_value = {"CachesDeleted": None, "SpaceReclaimed": 0}
		message, details, cleaned = owner.prune_builds()
		assert details == "" and cleaned is False, message
		assert message == i18n.get_text("prune_nothing", i18n.get_text("button_builds")), message

		slow.api.prune_builds.side_effect = Exception("boom")
		message, details, cleaned = owner.prune_builds()
		assert details is None and message.startswith(i18n.get_text("error_prune_builds")) and "boom" in message, message

		callbacks = harness.keyboard_callbacks(dcb.prune_types_keyboard("h_local"))
		assert "prune|confirmPruneBuilds|h_local" in callbacks, callbacks
		captured = {}
		dcb.send_message = lambda **kwargs: captured.update(kwargs)
		dcb.confirm_prune("Builds", "h_local")
		assert "prune|pruneBuilds|h_local" in harness.keyboard_callbacks(captured["reply_markup"])
		assert i18n.get_text("confirm_prune_builds") in captured["message"], captured["message"]

		# One list of kinds each side, and both have it.
		assert "builds" in dcb.SCHEDULE_PRUNE_TYPES
		assert {kind.lower() for kind, _ in dcb.PRUNE_TYPES} == set(dcb.SCHEDULE_PRUNE_TYPES)
		for kind in dcb.SCHEDULE_PRUNE_TYPES:
			assert callable(getattr(owner, f"prune_{kind}")), kind
		task = schedule_manager.check({"name": "caché", "cron": "@weekly", "action": "prune",
										"prune_type": "builds", "host": "h_local"})
		assert task["prune_type"] == "builds", task
	finally:
		host_registry.slow_client, dcb.send_message = original_slow, original_send
		_restore_hosts()


def test_what_counts_as_a_prune_that_removed_something():
	assert dcb._pruned_anything({"NetworksDeleted": ["old_net"]}) is True
	assert dcb._pruned_anything({"ContainersDeleted": ["abc"], "SpaceReclaimed": 0}) is True
	assert dcb._pruned_anything({"SpaceReclaimed": 1024}) is True
	assert dcb._pruned_anything({"ImagesDeleted": None, "SpaceReclaimed": 0}) is False
	assert dcb._pruned_anything({"VolumesDeleted": [], "SpaceReclaimed": 0}) is False
	assert dcb._pruned_anything(None) is False


def test_only_the_daemons_own_refusal_means_the_shell_is_missing():
	"""Output that merely mentioned the error ran the command twice more."""
	manager = dcb.DockerManager("h_local")
	missing = MagicMock(exit_code=126, output=b'OCI runtime exec failed: exec failed: unable to start container process: exec: "sh": executable file not found in $PATH: unknown')
	printed = MagicMock(exit_code=1, output=b"deploying...\nunable to start container process: web\n")
	assert manager._is_executable_missing(missing, "sh") is True
	assert manager._is_executable_missing(missing, "bash") is False
	assert manager._is_executable_missing(printed, "sh") is False


def test_a_confirmed_command_is_handed_out_once():
	"""Read and cleared apart, a double tap ran the command twice."""
	command_id = dcb.save_command_cache("reboot")
	assert dcb.take_command_cache(command_id) == "reboot"
	assert dcb.take_command_cache(command_id) is None


def test_someone_who_is_not_an_admin_is_told_once_an_hour():
	"""Answering every message let anyone fill the queue the notifications go through."""
	queued = []
	original = dcb.message_queue.add_message
	dcb.message_queue.add_message = lambda *a, **kw: queued.append(a)
	dcb._not_admin_told.clear()
	try:
		dcb.tell_not_admin(999, "x")
		dcb.tell_not_admin(999, "x")
		assert len(queued) == 1, queued
	finally:
		dcb.message_queue.add_message = original
		dcb._not_admin_told.clear()


def test_a_button_from_another_chat_does_nothing():
	"""Only where commands are taken: a message left in an old group kept working there."""
	ran = []
	spec = callback_registry.get("settingsHosts")
	original = spec.handler
	spec.handler = lambda ctx: ran.append(ctx)
	try:
		press = MagicMock()
		press.data, press.id = "settingsHosts", "q1"
		press.from_user.id = int(next(iter(dcb.ADMIN_IDS)))
		press.message.id = press.message.message_id = 2
		press.message.chat.id, press.message.chat.type = -100123, "supergroup"
		dcb.button_controller(press)
		assert ran == []
	finally:
		spec.handler = original


def test_a_picker_longer_than_a_keyboard_comes_in_pages():
	"""More than about a hundred buttons and Telegram refused the whole message."""
	_with_hosts([HOST_FIXTURE[0]], unreachable=())
	containers = [_container(f"c{index:03d}", "running") for index in range(120)]
	try:
		_text, markup, _ = dcb.picker_screen(containers, "Logs", host_id="h_local")
		seen = harness.keyboard_callbacks(markup)
		assert sum(1 for c in seen if c.startswith("logs|")) == dcb.UPDATE_KEYBOARD_PAGE_SIZE
		assert "pickPage|Logs|h_local|1" in seen, seen[-5:]
		_text, markup, _ = dcb.picker_screen(containers, "Logs", host_id="h_local", page=1)
		assert sum(1 for c in harness.keyboard_callbacks(markup) if c.startswith("logs|")) == 40
		assert dcb.count_actionable_buttons(markup) == 40, "las flechas no son botones de contenedor"
	finally:
		_restore_hosts()


def test_compose_of_a_stopped_container_does_not_start_it():
	"""A stopped container fell through to "run" in the /compose picker."""
	_with_hosts([HOST_FIXTURE[0]], unreachable=())
	try:
		_text, markup, _ = dcb.picker_screen([_container("old", "exited")], "Compose", host_id="h_local")
		seen = harness.keyboard_callbacks(markup)
		assert any(c.startswith("compose|") for c in seen), seen
		assert not any(c.startswith("run|") for c in seen), seen
	finally:
		_restore_hosts()


def test_the_update_check_skips_a_container_gone_since_the_listing():
	"""A NotFound there threw away everything already found on the host."""
	import docker
	_with_hosts([HOST_FIXTURE[0]], unreachable=())
	gone = _container("qbittorrent", "running", image="qbit:latest")
	gone.listed = True
	gone.reload.side_effect = docker.errors.NotFound("gone")
	plex = _container("plex", "running", image="plex:latest")
	plex.image.id = "sha256:old"
	owner = MagicMock()
	owner.client.api.pull.return_value = []
	owner.client.images.get.return_value = MagicMock(id="sha256:new")
	try:
		found, _ = dcb.DockerUpdateMonitor()._check_host(HOST_FIXTURE[0], owner, False, [gone, plex])
		assert [name for _, name in found] == ["plex"], found
	finally:
		dcb.save_container_update_status("plex:latest", "plex", None, "h_local")
		_restore_hosts()


class _FollowedLogs:
	"""
	A /logs followed in milliseconds instead of seconds, with the log, what
	is sent and every edit in the open.
	"""

	def __init__(self, every=0.05, lasting=0.4):
		self.log = {"web": "uno", "db": "uno"}
		self.edits = []
		self.sent = []
		self.editable = True
		self._timing = (every, lasting)

	def __enter__(self):
		self._original = (dcb.read_logs, dcb.edit_message_text_sync, dcb.send_message, dcb.save_container_refs,
							dcb.LOGS_FOLLOW_EVERY, dcb.LOGS_FOLLOW_FOR)
		dcb.LOGS_FOLLOW_EVERY, dcb.LOGS_FOLLOW_FOR = self._timing
		dcb.read_logs = lambda ref, name: None if self.log[name] is None else f"<pre>{self.log[name]}</pre>"
		dcb.save_container_refs = lambda *a, **k: None

		def edit(text, chat_id, message_id, parse_mode="html", reply_markup=None, gone=None):
			self.edits.append((chat_id, message_id, text, harness.keyboard_callbacks(reply_markup)))
			return MagicMock() if self.editable else None

		def send(message=None, reply_markup=None, **kw):
			sent = MagicMock(message_id=50 + len(self.sent))
			sent.chat.id = kw.get("chat_id") or 1
			self.sent.append((message, harness.keyboard_callbacks(reply_markup)))
			return sent

		dcb.edit_message_text_sync = edit
		dcb.send_message = send
		return self

	def __exit__(self, *exc):
		self.settle()
		(dcb.read_logs, dcb.edit_message_text_sync, dcb.send_message, dcb.save_container_refs,
			dcb.LOGS_FOLLOW_EVERY, dcb.LOGS_FOLLOW_FOR) = self._original

	def settle(self, seconds=3):
		"""Waits until nothing is being followed."""
		deadline = time.time() + seconds
		while dcb.log_followers._following and time.time() < deadline:
			time.sleep(0.01)
		assert not dcb.log_followers._following, "un seguimiento no ha terminado"


def _following(text):
	return text.endswith(f"<footer>{i18n.get_text('logs_following', dcb.LOGS_FOLLOW_EVERY)}</footer>")


def _resting(text):
	return i18n.get_text("logs_paused", "").rstrip() in text and not _following(text)


def test_logs_are_followed_for_a_while_and_then_rest():
	"""
	Like `tail -f`, for half a minute: the message is repainted when the log
	moves, never when it has not —an edit that changes nothing still counts
	against Telegram's limits— and then left at rest saying when it was read.
	"""
	with _FollowedLogs() as followed:
		dcb.logs("h_local:abc12", "web")
		text, buttons = followed.sent[0]
		assert _following(text) and buttons == ["logsPause|h_local:abc12", "pickFrom|Logs|h_local:abc12", "cerrar"], followed.sent
		time.sleep(0.12)
		followed.log["web"] = "uno\ndos"
		followed.settle()
		texts = [text for _chat, _message, text, _buttons in followed.edits]
		assert any("dos" in text and _following(text) for text in texts), texts
		assert len(texts) <= 2, f"edita aunque el log no cambie: {texts}"
		_chat, _message, last, buttons = followed.edits[-1]
		assert _resting(last) and "dos" in last, last
		# How long ago, which the app counts: the message is not touched again.
		assert re.search(r'<tg-time unix="(\d+)" format="r">', last) and abs(
			int(re.search(r'unix="(\d+)"', last)[1]) - time.time()) < 5, last
		assert buttons == ["logsFollow|h_local:abc12", "pickFrom|Logs|h_local:abc12", "cerrar"], buttons


def test_pausing_rests_at_once_and_resuming_follows_again():
	with _FollowedLogs(lasting=5) as followed:
		dcb.logs("h_local:abc12", "web")
		started = time.time()
		dcb.log_followers.pause("h_local:abc12", "web", 1, 50)
		followed.settle()
		assert time.time() - started < 1, "la pausa esperó a que acabara el seguimiento"
		assert len(followed.edits) == 1 and _resting(followed.edits[0][2]), followed.edits

		dcb.LOGS_FOLLOW_FOR = 0.2
		dcb.log_followers.follow("h_local:abc12", "web", 1, 50)
		followed.settle()
		first, last = followed.edits[1][2], followed.edits[-1][2]
		assert _following(first) and _resting(last), followed.edits


def test_a_closed_log_message_stops_being_followed():
	"""Closing deletes the message: the next edit fails, and with it the thread."""
	with _FollowedLogs() as followed:
		followed.editable = False
		dcb.logs("h_local:abc12", "web")
		followed.log["web"] = "dos"
		followed.settle()
		assert len(followed.edits) == 1, followed.edits


def test_one_log_is_followed_per_chat():
	"""Two at once in a group would be twenty-four edits a minute, past the twenty it takes."""
	with _FollowedLogs(lasting=5) as followed:
		dcb.logs("h_local:abc12", "web")
		dcb.logs("h_local:def34", "db")
		time.sleep(0.1)
		assert [(chat, message) for chat, message, _text, _buttons in followed.edits] == [(1, 50)], followed.edits
		assert _resting(followed.edits[0][2])
		assert list(dcb.log_followers._following) == [1] and dcb.log_followers._following[1]["message"] == 51
		dcb.log_followers.pause("h_local:def34", "db", 1, 51)


def test_resuming_twice_follows_once():
	with _FollowedLogs(lasting=0.3) as followed:
		dcb.log_followers.follow("h_local:abc12", "web", 1, 50)
		dcb.log_followers.follow("h_local:abc12", "web", 1, 50)
		followed.settle()
		assert _resting(followed.edits[-1][2]), followed.edits
		assert sum(1 for edit in followed.edits if _resting(edit[2])) == 1, followed.edits


def test_a_log_followed_before_a_restart_can_still_be_paused():
	"""Its thread is gone, but the message still says it is following."""
	with _FollowedLogs() as followed:
		dcb.log_followers.pause("h_local:abc12", "web", 1, 77)
		assert len(followed.edits) == 1 and _resting(followed.edits[0][2]), followed.edits


def test_a_log_that_cannot_be_read_any_more_rests_as_last_read():
	with _FollowedLogs() as followed:
		dcb.logs("h_local:abc12", "web")
		followed.log["web"] = None
		followed.settle()
		last = followed.edits[-1][2]
		assert _resting(last) and "uno" in last, last


def test_the_log_window_keeps_the_end_from_a_whole_line_and_fits_telegram():
	"""
	The window drops the oldest at the top. It was cut by Python characters,
	mid-line, and a log full of emoji —two of Telegram's each— went past 4096
	and the message was refused.
	"""
	def units(text):
		return len(text.encode("utf-16-le")) // 2

	lines = "\n".join(f"línea {number}" for number in range(1, 500))
	tail = formatting.telegram_tail(lines, 100)
	assert tail.endswith("línea 499") and units(tail) <= 100, tail
	assert tail.split("\n")[0].startswith("línea ") and tail.split("\n")[0] in lines.split("\n"), tail
	# Cut right after a newline, the first line is already whole and stays.
	assert formatting.telegram_tail("aaa\nbbb\nccc", 7) == "bbb\nccc"
	# A single line longer than the window is all there is: its end, rather than nothing.
	assert formatting.telegram_tail("x" * 50, 10) == "x" * 10
	assert formatting.telegram_tail("corto", 100) == "corto"

	emoji = "\n".join("🚀🔥🎉 ok" for _ in range(2000))
	assert units(formatting.telegram_tail(emoji, 3500)) <= 3500

	manager = dcb.DockerManager("h_local")
	container = MagicMock()
	container.logs.return_value = emoji.encode()
	manager.client = MagicMock()
	manager.client.containers.get.return_value = container
	body = manager.show_logs("abc12", "web")
	shown = html.unescape(re.sub(r"<[^>]+>", "", dcb.logs_message(body, True, dcb.datetime.now())))
	assert units(shown) < 4096, units(shown)


def test_exec_output_fits_telegram_and_the_rest_goes_as_a_file():
	"""Cut at 3500 of Python's characters, a command printing emoji went past 4096 and nothing arrived."""
	def units(text):
		return len(text.encode("utf-16-le")) // 2

	assert formatting.telegram_head("🚀" * 10, 7) == "🚀" * 3
	assert formatting.telegram_head("corto", 100) == "corto"
	sent, documents = [], []
	original = (dcb.send_message, dcb.send_document)
	dcb.send_message = lambda **kw: sent.append(kw.get("message", "")) or MagicMock()
	dcb.send_document = lambda **kw: documents.append(kw) or MagicMock()
	try:
		output = "\n".join("🚀🔥🎉 ok" for _ in range(1000))
		dcb._send_exec_result("h_local:abc12", "web", "🎉" * 400, (output, 2))
		shown = html.unescape(re.sub(r"<[^>]+>", "", sent[-1]))
		assert units(shown) < 4096, units(shown)
		assert len(documents) == 1, "lo que no cabe va en un fichero"
		sent.clear(), documents.clear()
		dcb._send_exec_result("h_local:abc12", "web", "echo hola", ("🚀 hola", 0))
		assert "🚀 hola" in sent[-1] and documents == []
	finally:
		dcb.send_message, dcb.send_document = original


def test_logs_are_read_from_the_end_and_in_any_encoding():
	"""The whole history was downloaded, and one byte that was not UTF-8 failed every /logs."""
	manager = dcb.DockerManager("h_local")
	container = MagicMock()
	container.logs.return_value = b"caf\xe9 listo\n"
	manager.client = MagicMock()
	manager.client.containers.get.return_value = container
	text = manager.show_logs("abc12", "web")
	assert container.logs.call_args.kwargs.get("tail") == dcb.LOGS_TAIL_LINES
	assert "listo" in text
	container.logs.return_value = iter([b"a" * 10, b"\nb" * 5])
	original = dcb.LOGFILE_MAX_BYTES
	dcb.LOGFILE_MAX_BYTES = 8
	try:
		text, cut = manager.show_logs_raw("abc12", "web")
		assert cut and len(text.encode()) <= 8, (text, cut)
	finally:
		dcb.LOGFILE_MAX_BYTES = original
	manager.client.containers.get.side_effect = Exception("gone")
	assert manager.show_logs_raw("abc12", "web") is None
	assert manager.get_docker_compose("abc12", "web") is None


def test_a_failed_update_that_never_stopped_the_parent_leaves_the_dependents():
	"""A refused update still recreated the services sharing its network."""
	parent = MagicMock(id="p" * 64)
	parent.attrs = {"State": {"StartedAt": "2026-10-01T00:00:00Z", "Running": True}}
	plan = types.SimpleNamespace(old_id="p" * 64, old_started_at="2026-10-01T00:00:00Z")
	assert dcb._parent_untouched(plan, parent) is True
	parent.attrs = {"State": {"StartedAt": "2026-10-19T10:00:00Z", "Running": True}}
	assert dcb._parent_untouched(plan, parent) is False, "se paró y se volvió a arrancar"
	assert dcb._parent_untouched(plan, None) is False


def test_a_lone_match_with_a_silent_host_is_asked_about():
	"""A '/stop plex' meant for the silent host's plex stopped the namesake without asking."""
	plex = _container("plex", "running")
	original = (dcb.hosts_with_containers, dcb.unreachable_hosts)
	dcb.hosts_with_containers = lambda comando="": [(HOST_FIXTURE[0], None, [plex])]
	try:
		dcb.unreachable_hosts = lambda sections: [HOST_FIXTURE[1]]
		ref, _name, candidates = dcb.resolve_container_argument("plex")
		assert ref is None and len(candidates) == 1
		dcb.unreachable_hosts = lambda sections: []
		ref, _name, candidates = dcb.resolve_container_argument("plex")
		assert ref and not candidates
	finally:
		dcb.hosts_with_containers, dcb.unreachable_hosts = original


def test_a_split_listing_never_ends_in_an_empty_piece():
	"""The last piece carries the keyboard, and '<pre></pre>' alone is refused."""
	lines = ["<pre>"] + [f"🟢 {'n' * 30}{index}" for index in range(400)] + ["</pre>"]
	for budget in range(1000, 1400, 7):
		for piece in dcb.split_for_telegram("\n".join(lines), budget):
			assert re.sub(r"</?\w+>", "", piece).strip(), (budget, piece)


def test_a_registry_cannot_send_the_bot_anywhere_for_a_token():
	"""The realm comes in the registry's answer and was asked whatever it was."""
	assert dcb._realm_allowed("https://auth.docker.io/token", "https://registry-1.docker.io/v2/x")
	assert not dcb._realm_allowed("http://auth.example.com/token", "https://registry.example.com/v2/x")
	assert not dcb._realm_allowed("https://192.168.1.1/reboot", "https://registry.evil.tld/v2/x")
	assert dcb._realm_allowed("https://192.168.1.5/token", "https://192.168.1.5:5000/v2/x")
	assert dcb._realm_allowed("http://localhost:5001/token", "http://localhost:5000/v2/x")


def test_a_scheduled_mute_never_shortens_a_longer_one():
	"""A half-hour task cut a mute until morning short."""
	original = dcb.send_message
	dcb.send_message = lambda **kw: MagicMock()
	try:
		dcb.mute(480)
		until = dcb._mute_until()
		dcb.mute(30, extend_only=True)
		assert dcb._mute_until() == until
		dcb.mute(600, extend_only=True)
		assert dcb._mute_until() > until
	finally:
		dcb.unmute()
		dcb.send_message = original


def test_the_platform_manifest_decides_an_update_on_containerd():
	"""A republished index changed the id, not what this container runs."""
	container = MagicMock()
	container.attrs = {"ImageManifestDescriptor": {"digest": "sha256:amd64"}}
	image = MagicMock(id="sha256:newindex")
	client = MagicMock()
	client.api._result.return_value = {"Manifests": [
		{"Kind": "image", "ID": "sha256:amd64"}, {"Kind": "attestation", "ID": "sha256:att"}]}
	assert dcb.same_running_manifest(client, container, "sha256:oldindex", image) is True
	client.api._result.return_value = {"Manifests": [{"Kind": "image", "ID": "sha256:other"}]}
	assert dcb.same_running_manifest(client, container, "sha256:oldindex", image) is False
	container.attrs = {}
	assert dcb.same_running_manifest(client, container, "sha256:oldindex", image) is False


def test_a_reply_outside_a_forum_is_in_the_general_topic():
	"""Telegram fills message_thread_id in any reply; only forums have topics."""
	message = MagicMock()
	message.chat.is_forum = False
	message.message_thread_id = 4242
	assert dcb.topic_of(message) == 1
	message.chat.is_forum = True
	assert dcb.topic_of(message) == 4242


def test_the_bots_own_token_stays_out_of_its_compose():
	"""Sent in the clear, it stayed in the group's history."""
	original = dcb.extract_container_config, dcb.ComposeGenerator
	class Generator:
		def __init__(self, name, config):
			pass
		def to_yaml(self):
			return f"environment:\n  - TELEGRAM_TOKEN={dcb.TELEGRAM_TOKEN}\n"
	dcb.extract_container_config, dcb.ComposeGenerator = (lambda container: {}), Generator
	try:
		text = dcb.generate_docker_compose(MagicMock())
		assert dcb.TELEGRAM_TOKEN not in text and "${TELEGRAM_TOKEN}" in text, text
	finally:
		dcb.extract_container_config, dcb.ComposeGenerator = original


def test_a_silent_host_does_not_make_a_button_say_the_container_is_gone():
	"""It closed the list of updates and said the container did not exist."""
	import host_registry
	original = dcb.manager
	def unreachable(host_id=None):
		raise host_registry.HostUnavailable(host_id, "timed out")
	dcb.manager = unreachable
	try:
		assert dcb.locate_container_on_host("h_nas", "plex") == (None, "timed out")
	finally:
		dcb.manager = original


def test_the_shutdown_waits_for_dependents_being_restarted():
	"""Stopped while they waited for their parent, they stayed stopped."""
	seen = []
	wrapped = dcb._counted_as_dependents_work(lambda: seen.append(dcb.dependents_in_progress()))
	wrapped()
	assert seen == [1] and dcb.dependents_in_progress() == 0


# --- Lo que hace la comprobación con cada contenedor ---------------------------

def test_a_dcb_label_decides_over_the_setting_chosen_in_the_bot():
	"""
	The label is in the compose and the bot cannot change it, so it wins
	whatever it says, `=false` included. Ignoring wins over updating, as it
	always has.
	"""
	_with_hosts(HOST_FIXTURE, unreachable=())
	try:
		store.set_container_update_mode("h_nas", "plex", "auto")
		assert dcb.update_mode("h_nas", "plex", {}) == ("auto", None)
		assert dcb.update_mode("h_local", "plex", {}) == (None, None)
		assert dcb.update_mode("h_nas", "plex", {dcb.LABEL_AUTO_UPDATE: "false"}) == (None, dcb.LABEL_AUTO_UPDATE)
		assert dcb.update_mode("h_nas", "plex", {dcb.LABEL_IGNORE_CHECK_UPDATES: ""}) == (
			"ignore", dcb.LABEL_IGNORE_CHECK_UPDATES)
		both = {dcb.LABEL_IGNORE_CHECK_UPDATES: "", dcb.LABEL_AUTO_UPDATE: ""}
		assert dcb.update_mode("h_nas", "plex", both)[0] == "ignore"
		# Whatever a listing hands over that is not a dict is no label at all.
		assert dcb.update_mode("h_nas", "plex", MagicMock()) == ("auto", None)
	finally:
		store.set_container_update_mode("h_nas", "plex", None)
		_restore_hosts()


def test_a_whole_project_is_checked_for_updates_and_answered_once():
	"""
	Checking a project was a tap on each of its containers and two messages
	for each. One button checks them all and answers once: the same list
	/updateall sends with the ones that have an update, or that all are up to
	date.
	"""
	_with_hosts([HOST_FIXTURE[0]], unreachable=())
	web = _container("web", "running", image="nginx:1")
	api = _container("api", "running", image="nginx:1")
	db = _container("db", "exited", image="postgres:17")
	ignored = _container("cache", "running", image="redis:8")
	broken = _container("worker", "running", image="gone:latest")
	for fake in (web, api, db, ignored, broken):
		fake.listed = False
		fake.image.id = f"sha256:local-{fake.attrs['Config']['Image']}"
	project = types.SimpleNamespace(containers=[web, api, db, ignored, broken])
	owner = dcb.manager("h_local")
	pulls = []
	remote = {"nginx:1": "sha256:new-nginx", "postgres:17": "sha256:local-postgres:17"}
	def fake_pull(client, image, container):
		pulls.append(image)
		if image not in remote:
			raise RuntimeError("manifest unknown")
		return types.SimpleNamespace(id=remote[image])
	sent, deleted, lists, headers, edits = [], [], [], [], []
	def fake_send(**kw):
		sent.append(kw.get("message", ""))
		return types.SimpleNamespace(message_id=len(sent), chat=types.SimpleNamespace(id=1))
	original = (owner.get_project_info, dcb.send_message, dcb.delete_message, dcb.pull_image,
				dcb.same_running_manifest, dcb.running_version, dcb.available_version, dcb.send_update_list,
				dcb.edit_message_text, dcb.PROJECT_CHECK_PROGRESS_EVERY)
	dcb.edit_message_text = lambda text, chat_id, message_id, **kw: edits.append((text, message_id))
	dcb.PROJECT_CHECK_PROGRESS_EVERY = 0
	owner.get_project_info = lambda name: project if name == "media" else None
	dcb.send_message = fake_send
	dcb.delete_message = lambda message_id, *a, **kw: deleted.append(message_id)
	dcb.pull_image = fake_pull
	dcb.same_running_manifest = lambda *a, **kw: False
	dcb.running_version = lambda host_id, container: "1.0"
	dcb.available_version = lambda image, reference: "1.1"
	dcb.send_update_list = lambda pairs, header=None, back=None: (lists.append(pairs), headers.append(header))
	was_checking = store.get("bot.check_updates")
	store.set("bot.check_updates", True)
	store.set_container_update_mode("h_local", "cache", "ignore")
	status = lambda fake: dcb.read_container_update_status(fake.attrs["Config"]["Image"], fake.name, "h_local")
	try:
		callbacks_ = harness.keyboard_callbacks(dcb.build_compose_project_level2_keyboard(
			project, "media", "CheckUpdate", "backToCheckUpdateLevel1", host_id="h_local"))
		whole = [data for data in callbacks_ if data.startswith("checkUpdateWholeProject|")]
		assert len(whole) == 1, callbacks_
		# On a row of its own, with going back and closing under it.
		rows = [[button.callback_data for button in row] for row in dcb.build_compose_project_level2_keyboard(
			project, "media", "CheckUpdate", "backToCheckUpdateLevel1", host_id="h_local").keyboard]
		assert rows[-2:] == [whole, ["backToCheckUpdateLevel1", "cerrar"]], rows
		assert "media" in dcb.resolve_project_hash(whole[0].split("|")[1])
		assert callback_registry.get("checkUpdateWholeProject").project_arg

		dcb.check_project_updates("media", "h_local")
		# One pull per image, the ignored one never asked for, the stopped one checked.
		assert sorted(pulls) == ["gone:latest", "nginx:1", "postgres:17"], pulls
		assert [[name for _ref, name in pairs] for pairs in lists] == [["api", "web"]], lists
		assert all(ref.startswith("h_local") for ref, _name in lists[0]), lists
		assert status(web) is True and status(api) is True and status(db) is False
		assert store.update_versions("h_local", "web") == ("1.0", "1.1")
		assert status(ignored) is None and status(broken) is None
		# The progress line goes, and what could not be checked is named.
		assert deleted == [1], deleted
		# It counts the four it checks on the line already there, not the ignored one.
		assert sent[0] == i18n.get_text("checking_project_updates", "media", "0/4"), sent
		assert edits == [(i18n.get_text("checking_project_updates", "media", f"{done}/4"), 1) for done in (1, 2, 3)], edits
		assert len(sent) == 2 and sent[1].startswith(i18n.get_text("error_checking_project_updates", "worker")), sent
		assert "manifest unknown" in sent[1], sent
		# The list says whose it is: in the chat it read like the fleet's.
		assert headers == [i18n.get_text("available_updates_project", 2, "media")], headers
		assert dcb.available_updates_text(lists[0], headers[0]).startswith(headers[0])

		# Services checked in no time do not repaint it once each.
		dcb.PROJECT_CHECK_PROGRESS_EVERY = 3600
		edits.clear(); deleted.clear(); sent.clear()
		dcb.check_project_updates("media", "h_local")
		assert edits == [] and deleted == [1], (edits, deleted)

		# Nothing pending and nothing failed: one line saying so.
		remote.update({"nginx:1": "sha256:local-nginx:1", "gone:latest": "sha256:local-gone:latest"})
		sent.clear(); lists.clear(); headers.clear()
		dcb.check_project_updates("media", "h_local")
		assert not lists and sent[1:] == [i18n.get_text("already_updated_project", "media")], sent
		assert status(web) is False, "lo que ya no está pendiente sale de /updateall"

		sent.clear()
		dcb.check_project_updates("nope", "h_local")
		assert sent == [i18n.get_text("error_project_not_found", "nope")], sent

		# With the checks off the list could update nothing: no button.
		store.set("bot.check_updates", False)
		callbacks_ = harness.keyboard_callbacks(dcb.build_compose_project_level2_keyboard(
			project, "media", "CheckUpdate", "backToCheckUpdateLevel1", host_id="h_local"))
		assert not [data for data in callbacks_ if data.startswith("checkUpdateWholeProject|")], callbacks_
		assert callbacks_[-2:] == ["backToCheckUpdateLevel1", "cerrar"], callbacks_
	finally:
		(owner.get_project_info, dcb.send_message, dcb.delete_message, dcb.pull_image,
			dcb.same_running_manifest, dcb.running_version, dcb.available_version, dcb.send_update_list,
			dcb.edit_message_text, dcb.PROJECT_CHECK_PROGRESS_EVERY) = original
		store.forget_host_containers("h_local")
		for fake in (web, api, db, ignored, broken):
			dcb.save_container_update_status(fake.attrs["Config"]["Image"], fake.name, None, "h_local")
		store.set("bot.check_updates", was_checking)
		_restore_hosts()


def test_every_project_menu_offers_back_and_close_under_its_own_button():
	"""
	Inside a project there was only Volver: closing meant going back to the
	list first. What acts on the whole project sits on a row of its own, and
	the row under it is the navigation, as in /settings.
	"""
	_with_hosts([HOST_FIXTURE[0]], unreachable=())
	web, db, one_up, one_down = (_container(name, status) for name, status in (
		("web", "running"), ("db", "exited"), ("one_up", "running"), ("one_down", "exited")))
	project = types.SimpleNamespace(containers=[web, db, one_up, one_down])
	was_checking = store.get("bot.check_updates")
	store.set("bot.check_updates", True)
	whole = {"restart": "restartWholeProject", "run": "runWholeProject", "stop": "stopWholeProject",
			 "delete": "confirmDeleteWholeProject", "info": "openProject", "checkupdate": "checkUpdateWholeProject"}
	try:
		for name in callbacks.PROJECT_NAVIGATION_ACTIONS:
			action = name.lower()
			markup = dcb.build_compose_project_level2_keyboard(project, "media", name, "volver", host_id="h_local")
			rows = [[button.callback_data for button in row] for row in markup.keyboard]
			assert rows[-1] == ["volver", "cerrar"], (action, rows)
			if action in whole:
				assert len(rows[-2]) == 1 and rows[-2][0].startswith(f"{whole[action]}|"), (action, rows)
			else:
				assert not any("WholeProject" in data for row in rows for data in row), (action, rows)
			# The project's own button is nothing left to do: with every
			# container acted on, the menu goes back to the list.
			assert dcb.count_actionable_buttons(markup) == (2 if action in ("run", "stop", "exec") else 4), (action, rows)
		project.containers = [db, one_down]
		emptied = dcb.build_compose_project_level2_keyboard(project, "media", "Stop", "volver", host_id="h_local")
		assert len(emptied.keyboard) == 2 and dcb.count_actionable_buttons(emptied) == 0, emptied.keyboard
	finally:
		store.set("bot.check_updates", was_checking)
		_restore_hosts()


def test_checking_one_container_always_answers():
	"""
	/checkupdate on a container, on the comparison the other checks use. A pull
	the daemon cut halfway took the "downloading" line away and answered
	nothing; now whatever the check fails on says the image could not be pulled.
	What was known stays: forgotten, the next check announced it as new.
	"""
	_with_hosts([HOST_FIXTURE[0]], unreachable=())
	web = _container("web", "running", image="nginx:1")
	web.image.id = "sha256:local"
	owner = dcb.DockerManager("h_local")
	owner.client = MagicMock()
	owner.client.containers.get.return_value = web
	sent, deleted, outcome = [], [], {}
	def fake_send(**kw):
		sent.append(kw)
		return types.SimpleNamespace(message_id=len(sent), chat=types.SimpleNamespace(id=1))
	def fake_pull(client, image, container):
		if isinstance(outcome["remote"], Exception):
			raise outcome["remote"]
		return outcome["remote"]
	original = (dcb.send_message, dcb.delete_message, dcb.pull_image, dcb.same_running_manifest,
				dcb.running_version, dcb.available_version, dcb.save_container_cache)
	dcb.send_message = fake_send
	dcb.delete_message = lambda message_id, *a, **kw: deleted.append(message_id)
	dcb.pull_image = fake_pull
	dcb.same_running_manifest = lambda *a, **kw: False
	dcb.running_version = lambda host_id, container: "1.0"
	dcb.available_version = lambda image, reference: "1.1"
	dcb.save_container_cache = lambda *a, **kw: None
	status = lambda: dcb.read_container_update_status("nginx:1", "web", "h_local")
	try:
		outcome["remote"] = types.SimpleNamespace(id="sha256:new")
		owner.force_check_update("abc")
		assert deleted == [1] and len(sent) == 2, sent
		assert i18n.get_text("available_update") in sent[1]["message"] and "1.1" in sent[1]["message"]
		# As in the list of several: its name shows what changes.
		assert "confirmUpdate|h_local:" in sent[1]["message"], sent
		assert any(data.startswith("confirmUpdate|") for data in harness.keyboard_callbacks(sent[1]["reply_markup"]))
		assert status() is True and store.update_versions("h_local", "web") == ("1.0", "1.1")

		sent.clear(); deleted.clear()
		outcome["remote"] = types.SimpleNamespace(id="sha256:local")
		owner.force_check_update("abc")
		assert [dcb.buttons.without_buttons(kw["message"]) for kw in sent[1:]] == [i18n.get_text("already_updated", "web")], sent
		assert "open|h_local:" in sent[1]["message"], sent
		assert status() is False

		for failure in (RuntimeError("unexpected EOF"), None):
			sent.clear(); deleted.clear()
			dcb.save_container_update_status("nginx:1", "web", True, "h_local")
			outcome["remote"] = failure
			owner.force_check_update("abc")
			assert deleted == [1], deleted
			assert [kw["message"] for kw in sent[1:]] == [i18n.get_text("error_pulling_image", "nginx:1")], sent
			assert status() is True
	finally:
		(dcb.send_message, dcb.delete_message, dcb.pull_image, dcb.same_running_manifest,
			dcb.running_version, dcb.available_version, dcb.save_container_cache) = original
		dcb.save_container_update_status("nginx:1", "web", None, "h_local")
		_restore_hosts()


def test_an_ignored_container_is_never_pending():
	"""A /checkupdate on it records what it finds, and it stayed in /updateall for good."""
	_with_hosts([HOST_FIXTURE[0]], unreachable=())
	plex = _container("plex", "running", image="plex:latest")
	was_checking = store.get("bot.check_updates")
	store.set("bot.check_updates", True)
	try:
		dcb.save_container_update_status("plex:latest", "plex", True, "h_local")
		assert dcb.update_available(plex, "h_local") is True
		store.set_container_update_mode("h_local", "plex", "ignore")
		assert dcb.update_available(plex, "h_local") is False
	finally:
		store.set_container_update_mode("h_local", "plex", None)
		dcb.save_container_update_status("plex:latest", "plex", None, "h_local")
		store.set("bot.check_updates", was_checking)
		_restore_hosts()


def test_going_into_ignore_or_out_of_it_forgets_what_the_cache_knew():
	"""
	Kept, an update announced before ignoring was taken, once back out, for one
	already announced, and was never announced again.
	"""
	_with_hosts([HOST_FIXTURE[0]], unreachable=())
	cached = lambda: dcb.read_container_update_status("plex:latest", "plex", "h_local")
	try:
		dcb.save_container_update_status("plex:latest", "plex", True, "h_local")
		assert dcb.set_update_mode("h_local", "plex", {}, "plex:latest", "ignore") is None
		assert cached() is None
		dcb.save_container_update_status("plex:latest", "plex", True, "h_local")
		assert dcb.set_update_mode("h_local", "plex", {}, "plex:latest", None) is None
		assert cached() is None
		# Between the other two it stays: nothing it said stops being true.
		dcb.save_container_update_status("plex:latest", "plex", True, "h_local")
		assert dcb.set_update_mode("h_local", "plex", {}, "plex:latest", "auto") is None
		assert cached() is True
		assert store.container_update_mode("h_local", "plex") == "auto"
	finally:
		store.set_container_update_mode("h_local", "plex", None)
		dcb.save_container_update_status("plex:latest", "plex", None, "h_local")
		_restore_hosts()


def test_a_setting_is_refused_where_it_would_not_hold():
	_with_hosts([HOST_FIXTURE[0]], unreachable=())
	original = (dcb.own_container, dcb.CONTAINER_NAME)
	try:
		labelled = {dcb.LABEL_IGNORE_CHECK_UPDATES: ""}
		assert dcb.set_update_mode("h_local", "proxy", labelled, "proxy:latest", "auto") == dcb.get_text(
			"container_updates_by_label", dcb.LABEL_IGNORE_CHECK_UPDATES)
		assert dcb.set_update_mode("h_gone", "plex", {}, "plex:latest", "auto") == dcb.get_text("error_invalid_selection")
		# Unable to tell which container it is, the bot does not put what may
		# be itself on the ordinary update path: that stops it halfway. A
		# CONTAINER_NAME does not change that: it may well not match.
		dcb.own_container, dcb.CONTAINER_NAME = (lambda: None), "docker-controller-bot"
		assert dcb.set_update_mode("h_local", "dcb", {}, "dgongut/docker-controller-bot:latest", "auto") == dcb.get_text(
			"container_updates_maybe_the_bot")
		assert dcb.set_update_mode("h_local", "dcb", {}, "dgongut/docker-controller-bot:latest", "ignore") is None
		assert store.container_settings() == {"h_local": {"dcb": {"updates": "ignore"}}}
	finally:
		dcb.own_container, dcb.CONTAINER_NAME = original
		store.forget_host_containers("h_local")
		_restore_hosts()


def test_info_says_what_a_new_version_does_and_a_tap_moves_it_on():
	"""
	One button that says how it is set and, tapped, sets the next: tell me,
	update on its own, do not check. It carries the mode it sets, so a double
	tap lands once.
	"""
	ref = dcb.make_ref("h_local", "abc12")
	markup = dcb.info_markup(ref, True, False, ("auto", None, "ignore"))
	assert harness.keyboard_callbacks(markup) == [f"confirmUpdate|{ref}", f"infoSetUpdates|i|{ref}", "infoBack", "cerrar"]
	row = harness.keyboard_labels(markup)[1]
	assert row.startswith("🤖") and dcb.get_text("button_updates_auto") in row, row
	assert harness.keyboard_callbacks(dcb.info_markup(ref, False, False, (None, None, "auto")))[0] == f"infoSetUpdates|a|{ref}"
	assert harness.keyboard_callbacks(dcb.info_markup(ref, False, False, ("ignore", None, None)))[0] == f"infoSetUpdates|n|{ref}"
	labelled = harness.keyboard_labels(dcb.info_markup(ref, False, False, ("ignore", dcb.LABEL_IGNORE_CHECK_UPDATES, None)))
	assert labelled[0].startswith("🏷️"), labelled
	# An /info that could not be gathered has nothing to set.
	assert harness.keyboard_callbacks(dcb.info_markup(ref, False, False, None)) == ["infoBack", "cerrar"]


def test_tapping_in_info_goes_round_the_three_and_shows_it_in_place():
	_with_hosts([HOST_FIXTURE[0]], unreachable=())
	plex = _container("plex", "running", image="plex:latest")
	owner = dcb.manager("h_local")
	ref = dcb.make_ref("h_local", "abc12")
	repainted, answered = [], []
	originals = (dcb.find_container, dcb.edit_message_reply_markup_sync, dcb.answer_callback_quietly)
	dcb.find_container = lambda reference: (owner, plex)
	dcb.edit_message_reply_markup_sync = lambda chat_id, message_id, reply_markup=None: repainted.append(reply_markup)
	dcb.answer_callback_quietly = lambda call_id, text=None, show_alert=False: answered.append((text, show_alert))
	tap = lambda: callbacks.cb_infoSetUpdates(callback_registry.Context(
		call=MagicMock(id="q"), chatId=1, messageId=2, containerId=ref, containerName="plex",
		value=next(data for data in harness.keyboard_callbacks(repainted[-1] if repainted else dcb.live_info_markup(ref)) if data.startswith("infoSetUpdates")).split("|")[1]))
	try:
		seen = []
		for _ in range(3):
			tap()
			seen.append(store.container_update_mode("h_local", "plex"))
		assert seen == ["auto", "ignore", None], seen
		assert harness.keyboard_callbacks(repainted[-1])[-4:] == [f"infoSetUpdates|a|{ref}", f"infoSetNotifications|p|{ref}", "infoBack", "cerrar"]
		assert answered[-1] == (None, False)
		# The same button pressed twice before the repaint lands once.
		callbacks.cb_infoSetUpdates(callback_registry.Context(
			call=MagicMock(id="q"), chatId=1, messageId=2, containerId=ref, containerName="plex", value="a"))
		callbacks.cb_infoSetUpdates(callback_registry.Context(
			call=MagicMock(id="q"), chatId=1, messageId=2, containerId=ref, containerName="plex", value="a"))
		assert store.container_update_mode("h_local", "plex") == "auto"

		# Decided by a label: it says so, and nothing changes.
		plex.labels = {dcb.LABEL_AUTO_UPDATE: ""}
		callbacks.cb_infoSetUpdates(callback_registry.Context(
			call=MagicMock(id="q"), chatId=1, messageId=2, containerId=ref, containerName="plex", value="i"))
		assert answered[-1][1] is True and store.container_update_mode("h_local", "plex") == "auto", answered[-1]
	finally:
		dcb.find_container, dcb.edit_message_reply_markup_sync, dcb.answer_callback_quietly = originals
		store.forget_host_containers("h_local")
		_restore_hosts()


def _container_list(*containers, host_id="h_local"):
	return {"host": host_id, "page": 0, "several_hosts": False,
			"items": dcb.container_list_items(containers)}


def test_the_list_in_settings_shows_each_container_and_moves_it_on():
	"""
	One list for the three modes. Each button carries the mode it sets, never
	"next": two taps, or two admins on the same list, land on the same answer
	instead of going round twice.
	"""
	_with_hosts([HOST_FIXTURE[0]], unreachable=())
	plex, proxy, ha = (_container(n, "running") for n in ("plex", "proxy", "homeassistant"))
	ha.labels = {dcb.LABEL_AUTO_UPDATE: "", "other": "x"}
	original = dcb.DockerManager.container_named
	dcb.DockerManager.container_named = lambda self, name: {c.name: c for c in (plex, proxy, ha)}.get(name)
	try:
		store.set_container_update_mode("h_local", "proxy", "ignore")
		data = _container_list(plex, proxy, ha)
		assert data["items"][2][1] == {dcb.LABEL_AUTO_UPDATE: ""}, "guarda labels que no son suyas"
		text, markup = dcb.build_settings_containers_list(data)
		assert harness.keyboard_callbacks(markup)[:3] == [
			"ctrToggle|h_local|0|a", "ctrToggle|h_local|1|n", "ctrToggle|h_local|2|i"]
		labels = harness.keyboard_labels(markup)
		assert labels[:3] == ["🔔 plex", "🚫 proxy", "🏷️🔄 homeassistant"], labels

		assert dcb.toggle_in_container_list(data, 0, "auto") is None
		assert dcb.toggle_in_container_list(data, 0, "auto") is None
		assert store.container_update_mode("h_local", "plex") == "auto", "un segundo toque lo ha movido otra vez"
		assert dcb.toggle_in_container_list(data, 0, "ignore") is None
		assert store.container_update_mode("h_local", "plex") == "ignore"
		assert dcb.toggle_in_container_list(data, 1, None) is None
		assert store.container_update_mode("h_local", "proxy") is None
		assert dcb.toggle_in_container_list(data, 2, "ignore") == dcb.get_text(
			"container_updates_by_label", dcb.LABEL_AUTO_UPDATE)
	finally:
		dcb.DockerManager.container_named = original
		store.forget_host_containers("h_local")
		_restore_hosts()


def test_the_per_container_screens_fit_and_keep_their_message():
	"""The callbacks fit in 64 bytes and repaint in place, however long the names."""
	_with_hosts(HOST_FIXTURE, unreachable=())
	long_named = _container("x" * 200, "running")
	try:
		screens = [dcb.build_settings_containers_hosts([(HOST_FIXTURE[0], None, []), (HOST_FIXTURE[1], None, [])],
													   ["h_local", "h_nas"])[1],
				   dcb.build_settings_containers_list(_container_list(*([long_named] * 120)))[1],
				   dcb.info_markup(dcb.make_ref("h_nas", "abc12"), True, True, (None, None, "auto"))]
		for markup in screens:
			for data in harness.keyboard_callbacks(markup):
				assert len(data.encode()) <= 64, data
				spec, _args = callback_registry.parse(data)
				# /info's own buttons hand the message over, as they always have.
				assert spec.keeps_message or spec.name in ("cerrar", "confirmUpdate", "run", "infoBack"), spec.name
		# A long list goes a page at a time.
		assert "ctrPage|h_local|1" in harness.keyboard_callbacks(screens[1])
	finally:
		_restore_hosts()


def test_one_pass_updates_everything_on_its_own_in_one_batch():
	"""
	Four containers on one host each left their own "✅ Updated", a minute
	apart. They go together now, as if ticked in /updateall: one call, across
	hosts, to the notification channel.
	"""
	_with_hosts(HOST_FIXTURE, unreachable=())
	listed = {"h_local": [], "h_nas": []}
	for host_id, names in (("h_local", ("dropbot",)), ("h_nas", ("web", "donate", "rosario"))):
		for name in names:
			container = _container(name, "running", image=f"{name}:latest")
			container.image.id = "sha256:old"
			listed[host_id].append(container)
	listed["h_nas"][0].labels = {dcb.LABEL_AUTO_UPDATE: ""}
	for host_id, name in (("h_local", "dropbot"), ("h_nas", "donate"), ("h_nas", "rosario")):
		store.set_container_update_mode(host_id, name, "auto")
	batches, counted = [], []
	everyone = {c.name: c for containers in listed.values() for c in containers}
	original = (dcb.DockerManager.list_containers, dcb.update_containers, dcb.find_live_container,
				dcb.runs_latest_image, dcb.DockerUpdateMonitor._announce, dcb.count_usage)
	dcb.DockerManager.list_containers = lambda self, comando="": listed[self.host_id]
	dcb.update_containers = lambda targets, send=None, **kw: batches.append(([n for _, n in targets], send, kw))
	everyone_now = dict(everyone)
	del everyone_now["rosario"]   # removed meanwhile
	dcb.find_live_container = lambda ref, name: (dcb.manager(dcb.ref_host(ref)), everyone_now.get(name))
	dcb.runs_latest_image = lambda ref, name: False
	dcb.DockerUpdateMonitor._announce = lambda self, found, new: None
	dcb.count_usage = counted.append
	try:
		for owner in dcb.managers():
			owner.client.api.pull = lambda repo, tag=None, **kwargs: []
			owner.client.images.get = lambda reference: MagicMock(id="sha256:new")
		dcb.DockerUpdateMonitor()._check_fleet(cold_cache=False)
		# What is already current by then is the batch's to leave out, quietly.
		assert batches == [(["dropbot", "web", "donate"], dcb.auto_update_send, {"report_up_to_date": False})], batches
		assert counted.count("auto_label_update") == 1 and counted.count("auto_bot_update") == 2, counted
	finally:
		(dcb.DockerManager.list_containers, dcb.update_containers, dcb.find_live_container,
			dcb.runs_latest_image, dcb.DockerUpdateMonitor._announce, dcb.count_usage) = original
		for host_id in ("h_local", "h_nas"):
			store.forget_host_containers(host_id)
			for name in everyone:
				dcb.save_container_update_status(f"{name}:latest", name, None, host_id)
		_restore_hosts()


def test_the_automatic_updates_ask_about_the_mute_on_every_message():
	"""A batch takes minutes, and a mute can start or end halfway through it."""
	sent = []
	original = dcb.send_message_to_notification_channel
	dcb.send_message_to_notification_channel = lambda message=None, **kw: sent.append(message) or "sent"
	try:
		store.state_set("mute_until", time.time() + 60)
		assert dcb.auto_update_send("one") is None
		store.state_set("mute_until", 0)
		assert dcb.auto_update_send("two") == "sent"
		assert sent == ["two"], sent
	finally:
		dcb.send_message_to_notification_channel = original
		store.state_set("mute_until", 0)


def test_one_update_failing_in_a_step_by_step_batch_does_not_stop_the_rest():
	"""
	A host that stops answering halfway through raised out of the batch, and
	everything after it —the bot's own update included— was left undone.
	"""
	calls, sent, _edited, _deleted, restore = _batch_stubs({}, extended=True, own=("bot",))
	perform = dcb.perform_container_update

	def failing(ref, name, tag=None, send_fn=None, hold_events=False):
		if name == "nginx":
			raise RuntimeError("host gone")
		return perform(ref, name, tag=tag, send_fn=send_fn, hold_events=hold_events)
	dcb.perform_container_update = failing
	try:
		dcb.update_containers(_targets("nginx", "plex", "bot"))
		assert [c[0] for c in calls] == ["plex", "bot"], calls
		assert any(dcb.get_text("updated_one_failed") in message for message in sent), sent
	finally:
		restore()


def test_the_settings_of_a_container_gone_for_a_month_are_forgotten_and_said():
	"""
	What a label now decides goes quietly, the rest after the grace period and
	with a message. A host that does not answer keeps everything.
	"""
	_with_hosts(HOST_FIXTURE, unreachable=())
	plex, proxy = _container("plex", "running"), _container("proxy", "running")
	proxy.labels = {dcb.LABEL_IGNORE_CHECK_UPDATES: ""}
	store.set_container_update_mode("h_local", "plex", "auto")
	store.set_container_update_mode("h_local", "proxy", "auto")
	store.set_container_update_mode("h_local", "gone", "ignore")
	store.set_container_update_mode("h_nas", "radarr", "auto")
	sent = []
	original = dcb.send_message_to_notification_channel
	dcb.send_message_to_notification_channel = lambda message=None, **kw: sent.append(message)
	month = dcb.CONTAINER_SETTINGS_GRACE_DAYS * 24 * 60 * 60
	try:
		sections = [(HOST_FIXTURE[0], None, [plex, proxy])]
		assert dcb.forget_gone_container_settings(sections, now=0) == []
		assert store.container_update_mode("h_local", "proxy") is None, "la label manda y el ajuste seguía debajo"
		assert sent == []
		assert dcb.forget_gone_container_settings(sections, now=month) == [("h_local", "gone")]
		assert len(sent) == 1 and "gone" in sent[0], sent
		assert store.container_update_mode("h_local", "plex") == "auto"
		assert store.container_update_mode("h_nas", "radarr") == "auto", "un host que no respondía ha perdido sus ajustes"
	finally:
		dcb.send_message_to_notification_channel = original
		for host_id in ("h_local", "h_nas"):
			store.forget_host_containers(host_id)
		store.state_set("containers_absent", {})
		_restore_hosts()


def test_removing_a_host_or_deleting_from_the_bot_forgets_the_settings():
	import host_registry
	_with_hosts(HOST_FIXTURE, unreachable=())
	try:
		store.set_container_update_mode("h_nas", "plex", "auto")
		store.set_container_update_mode("h_local", "plex", "auto")
		assert "📦" in dcb.build_settings_host_remove("h_nas")[0]
		assert host_registry.remove_host("h_nas") is True
		assert store.container_settings() == {"h_local": {"plex": {"updates": "auto"}}}

		dcb.save_container_update_status("plex:latest", "plex", True, "h_local")
		owner = dcb.manager("h_local")
		owner.client.containers.get = lambda _id: _container("plex", "exited")
		assert dcb.get_text("confirm_delete_settings") in _sent_by(dcb.confirm_delete, dcb.make_ref("h_local", "abc12"), "plex")
		owner.delete("abc12", "plex")
		assert store.container_settings() == {}
		assert dcb.read_container_update_status("plex:latest", "plex", "h_local") is None
	finally:
		store.forget_host_containers("h_local")
		_restore_hosts()


def _sent_by(function, *args):
	"""The text `function` sends, which it does rather than return it."""
	sent = []
	original = dcb.send_message
	dcb.send_message = lambda message="", **kw: sent.append(message)
	try:
		function(*args)
	finally:
		dcb.send_message = original
	return "\n".join(sent)


def test_an_automatic_batch_leaves_out_what_is_already_current_without_a_word():
	"""A summary saying "already up to date" about something nobody asked for is noise."""
	calls, sent, _edited, _deleted, restore = _batch_stubs({}, current=("plex",))
	try:
		dcb.update_containers(_targets("nginx", "plex"), report_up_to_date=False)
		assert [c[0] for c in calls] == ["nginx"], calls
		assert not any("plex" in message for message in sent), sent
		sent.clear()
		dcb.update_containers(_targets("nginx", "plex"))
		assert any("plex" in message for message in sent), "por /updateall sí se dice"
	finally:
		restore()


def test_what_an_update_warns_about_on_its_own_goes_where_its_batch_reports():
	"""
	The old container left behind went to the chat even from an automatic
	update, and even while muted: it took the chat of a progress message that
	a summarised batch never has.
	"""
	calls, sent, _edited, _deleted, restore = _batch_stubs({})
	warned = []

	def perform(ref, name, tag=None, send_fn=None, hold_events=False):
		dcb.update_notify("h_local", None)("left behind")
		return dcb.UpdateOutcome(True, "")
	dcb.perform_container_update = perform
	try:
		dcb.update_containers(_targets("nginx"), send=warned.append)
		assert any("left behind" in text for text in warned), warned
		assert not any("left behind" in (text or "") for text in sent), sent
		# Outside a batch that says where, it is the chat, as it was.
		dcb.update_notify("h_local", None)("left behind")
		assert any("left behind" in (text or "") for text in sent), sent
	finally:
		restore()


def test_a_tap_on_a_list_the_message_no_longer_shows_lands_on_nothing():
	"""
	The buttons carried only a position, and the option and the host came from
	whatever list the message held by then: a late tap, or a second admin,
	toggled whatever was in that place of another list.
	"""
	_with_hosts([HOST_FIXTURE[0]], unreachable=())
	answered = []
	original = (dcb.answer_callback_quietly, dcb.edit_message_reply_markup)
	dcb.answer_callback_quietly = lambda call_id, text=None, show_alert=False: answered.append((text, show_alert))
	dcb.edit_message_reply_markup = lambda *a, **kw: answered.append("keyboard removed")
	try:
		data = _container_list(_container("plex", "running"))
		dcb.save_container_list(1, 2, data)
		press = lambda field, index="0": callback_registry.Context(
			call=MagicMock(id="q"), chatId=1, messageId=2, field=field, containerIdx=index, value="a")
		callbacks.cb_ctrToggle(press("h_nas"))   # from another host's list
		callbacks.cb_ctrToggle(press("h_local", index="5"))   # past its end
		assert store.container_settings() == {}
		assert answered == [(dcb.get_text("settings_containers_expired"), True)] * 2, answered
		# Close takes the list with it.
		callbacks.cb_cerrar(callback_registry.Context(call=MagicMock(id="q"), chatId=1, messageId=2))
		assert dcb.load_container_list(1, 2, "h_local") is None
	finally:
		dcb.answer_callback_quietly, dcb.edit_message_reply_markup = original
		dcb.clear_container_list(1, 2)
		_restore_hosts()


def test_the_host_picker_offers_only_hosts_with_something_to_list():
	"""
	A host that answers with no containers opened an empty list; one that does
	not answer has its kept settings named, with or without a picker.
	"""
	_with_hosts(HOST_FIXTURE, unreachable=())
	edited = []
	original = (dcb.hosts_with_containers, dcb.edit_message_text)
	dcb.edit_message_text = lambda text, chat_id, message_id, reply_markup=None, **kw: edited.append((text, reply_markup))
	try:
		store.set_container_update_mode("h_nas", "radarr", "auto")
		dcb.hosts_with_containers = lambda: [(HOST_FIXTURE[0], None, [_container("plex", "running")]),
											 (HOST_FIXTURE[1], None, [])]
		dcb.show_settings_containers(1, 2)
		text, markup = edited[-1]
		assert "ctrToggle|h_local|0|a" in harness.keyboard_callbacks(markup), "no ha ido directo a la única lista"
		assert "nas" not in text, "nas responde: sus ajustes no están lejos"

		dcb.hosts_with_containers = lambda: [(HOST_FIXTURE[0], None, [_container("plex", "running")])]
		dcb.show_settings_containers(1, 2)
		text, markup = edited[-1]
		assert "<b>nas</b>" in text and "(1)" in text, text

		dcb.hosts_with_containers = lambda: []
		dcb.show_settings_containers(1, 2)
		text, markup = edited[-1]
		assert dcb.get_text("settings_containers_pick_host") not in text, text
		assert harness.keyboard_callbacks(markup) == ["settingsUpdates", "cerrar"]
	finally:
		dcb.hosts_with_containers, dcb.edit_message_text = original
		dcb.clear_container_list(1, 2)
		store.forget_host_containers("h_nas")
		_restore_hosts()


def test_going_back_from_the_choices_keeps_the_update_button_info_offered():
	"""
	/info reads the cache whether checks are on or not; the repaint asked
	update_available, which says no while they are off, and the button went.
	"""
	_with_hosts([HOST_FIXTURE[0]], unreachable=())
	plex = _container("plex", "running", image="plex:latest")
	ref = dcb.make_ref("h_local", "abc12")
	original = dcb.find_container
	dcb.find_container = lambda reference: (dcb.manager("h_local"), plex)
	was_checking = store.get("bot.check_updates")
	try:
		store.set("bot.check_updates", False)
		dcb.save_container_update_status("plex:latest", "plex", True, "h_local")
		assert f"confirmUpdate|{ref}" in harness.keyboard_callbacks(dcb.live_info_markup(ref))
		store.set_container_update_mode("h_local", "plex", "ignore")
		assert f"confirmUpdate|{ref}" not in harness.keyboard_callbacks(dcb.live_info_markup(ref))
	finally:
		dcb.find_container = original
		store.set("bot.check_updates", was_checking)
		store.forget_host_containers("h_local")
		dcb.save_container_update_status("plex:latest", "plex", None, "h_local")
		_restore_hosts()


def test_an_alert_is_cut_to_what_telegram_takes():
	"""Over 200 characters Telegram refuses it, and the tap shows nothing."""
	answered = []
	original = (dcb.edit_message_reply_markup_sync, dcb.answer_callback_quietly)
	dcb.edit_message_reply_markup_sync = lambda *a, **kw: None
	dcb.answer_callback_quietly = lambda call_id, text=None, show_alert=False: answered.append(text)
	try:
		dcb.repaint_markup("q", 1, 2, None, alert=dcb.get_text("container_updates_by_label", "x" * 300))
		assert len(answered[0]) == dcb.ALERT_MAX_LENGTH and answered[0].endswith("…"), answered
	finally:
		dcb.edit_message_reply_markup_sync, dcb.answer_callback_quietly = original


def test_the_first_check_is_remembered_once_it_has_written_something():
	"""
	With the cache emptied of its last entry, the next pass took itself for the
	first and saved real news as announced. A pass that checked nothing —every
	host down— does not count.
	"""
	class Waited(Exception):
		pass

	def wait(since=None):
		raise Waited()

	original = (dcb.DockerUpdateMonitor._check_fleet, dcb.wait_for_next_update_check)
	was_checking = store.get("bot.check_updates")
	saved_state = store.state_get("update_check_done")
	seen = []

	def one_pass(writes, decided=0, failed=0):
		def check(self, cold_cache):
			seen.append(cold_cache)
			self._decided, self._failed = decided, failed
			if writes:
				dcb.save_container_update_status("plex:latest", "plex", False, "h_local")
		dcb.DockerUpdateMonitor._check_fleet = check
		try:
			dcb.DockerUpdateMonitor().detectar_actualizaciones()
		except Waited:
			pass

	dcb.wait_for_next_update_check = wait
	store.set("bot.check_updates", True)
	entries = store.update_entries()
	decided = []
	try:
		store.clear_update_cache()
		store.state_set("update_check_done", False)
		one_pass(writes=False)
		assert store.update_check_done() is False
		# Something ignored, but a pull failed: still the first.
		one_pass(writes=False, decided=1, failed=1)
		assert store.update_check_done() is False
		# Everything ignored or stopped, and nothing failed: done, though the
		# cache has nothing to show for it.
		one_pass(writes=False, decided=2)
		assert store.update_check_done() is True
		store.state_set("update_check_done", False)
		one_pass(writes=True)
		dcb.save_container_update_status("plex:latest", "plex", None, "h_local")
		one_pass(writes=False)
		assert seen == [True, True, True, True, False], seen
	finally:
		dcb.DockerUpdateMonitor._check_fleet, dcb.wait_for_next_update_check = original
		store.set("bot.check_updates", was_checking)
		store.state_set("update_check_done", saved_state)
		for key, entry in entries.items():
			host_id, name = key.split(":", 1)
			store.set_update_status(host_id, name, entry.get("image"), entry.get("update"),
									checked_at=entry.get("checked"), versions=entry.get("versions"))


def test_info_shows_the_last_check_only_while_the_container_is_checked():
	checked = formatting.render_container_info(_info(last_check_at=time.time() - 600))
	assert i18n.get_text("info_last_check") in checked, checked
	ignored = formatting.render_container_info(_info(last_check_at=time.time() - 600, update_mode="ignore"))
	assert i18n.get_text("info_last_check") not in ignored, ignored


def test_telemetry_counts_what_was_chosen_in_the_bot_apart_from_the_labels():
	_with_hosts([HOST_FIXTURE[0]], unreachable=())
	labelled = _container("ha", "running")
	labelled.labels = {dcb.LABEL_AUTO_UPDATE: ""}
	chosen, ignored = _container("plex", "running"), _container("proxy", "running")
	store.set_container_update_mode("h_local", "plex", "auto")
	store.set_container_update_mode("h_local", "proxy", "ignore")
	# Under a label, a value kept in the bot counts for nothing.
	store.set_container_update_mode("h_local", "ha", "ignore")
	original = dcb.hosts_with_containers
	dcb.hosts_with_containers = lambda: [(HOST_FIXTURE[0], None, [labelled, chosen, ignored])]
	try:
		metrics = dcb.collect_telemetry_metrics()
		assert (metrics["containers_auto_update"], metrics["containers_ignore_updates"]) == (1, 0), metrics
		assert (metrics["containers_auto_update_bot"], metrics["containers_ignore_updates_bot"]) == (1, 1), metrics
	finally:
		dcb.hosts_with_containers = original
		store.forget_host_containers("h_local")
		_restore_hosts()


def test_what_is_no_longer_set_to_update_on_its_own_is_left_alone():
	"""
	A tap from "tell me" to "do not check" goes through "update on its own".
	If the check passed by just then, the batch at the end of the pass asks
	again and leaves it alone.
	"""
	_with_hosts([HOST_FIXTURE[0]], unreachable=())
	proxy = _container("proxy", "running")
	batches = []
	original = (dcb.find_live_container, dcb.update_containers)
	dcb.find_live_container = lambda ref, name: (dcb.manager("h_local"), proxy)
	dcb.update_containers = lambda targets, **kw: batches.append(targets)
	try:
		store.set_container_update_mode("h_local", "proxy", "ignore")
		dcb.DockerUpdateMonitor()._auto_update([("h_local", dcb.make_ref("h_local", "abc12"), "proxy", None)])
		assert batches == [], batches
		store.set_container_update_mode("h_local", "proxy", "auto")
		dcb.DockerUpdateMonitor()._auto_update([("h_local", dcb.make_ref("h_local", "abc12"), "proxy", None)])
		assert [[name for _, name in targets] for targets in batches] == [["proxy"]], batches
	finally:
		dcb.find_live_container, dcb.update_containers = original
		store.forget_host_containers("h_local")
		_restore_hosts()


# --- Cambiar la URL de un host -----------------------------------------------

def _url_flow_stubs():
	"""Captures what the URL change sends and edits, and returns the undo."""
	sent, edited = [], []
	original = (dcb.send_message, dcb.edit_message_text, dcb.host_registry.probe_new_url)
	dcb.send_message = lambda message="", reply_markup=None, **kw: sent.append((message, reply_markup)) or MagicMock()
	dcb.edit_message_text = lambda text, chat_id, message_id, reply_markup=None, **kw: edited.append((text, reply_markup))

	def undo():
		dcb.send_message, dcb.edit_message_text, dcb.host_registry.probe_new_url = original
	return sent, edited, undo


def test_a_remote_host_offers_to_change_its_url_and_the_local_one_does_not():
	_with_hosts(HOST_FIXTURE, unreachable=())
	try:
		assert "settingsHostUrl|h_nas" in harness.keyboard_callbacks(dcb.build_settings_host("h_nas")[1])
		assert not any(c.startswith("settingsHostUrl") for c in harness.keyboard_callbacks(dcb.build_settings_host("h_local")[1]))
	finally:
		_restore_hosts()


def test_the_same_docker_by_another_url_changes_straight_away():
	_with_hosts(HOST_FIXTURE, unreachable=())
	sent, _edited, undo = _url_flow_stubs()
	dcb.host_registry.probe_new_url = lambda host_id, url: True
	store.set_container_update_mode("h_nas", "plex", "auto")
	dcb.save_container_update_status("plex:latest", "plex", True, "h_nas")
	try:
		dcb.receive_host_url(4405089, "h_nas", "ssh://admin@nas")
		assert store.get("hosts")[1]["url"] == "ssh://admin@nas" and store.get("hosts")[1]["id"] == "h_nas"
		text, markup = sent[-1]
		assert dcb.get_text("settings_host_url_changed", dcb.host_alias("h_nas"), "ssh://admin@nas") in text, text
		assert "settingsHostUrl|h_nas" in harness.keyboard_callbacks(markup), "no ha vuelto a la pantalla del host"
		# Same machine: everything kept, the cache included.
		assert store.container_update_mode("h_nas", "plex") == "auto"
		assert dcb.read_container_update_status("plex:latest", "plex", "h_nas") is True
	finally:
		undo()
		store.forget_host_containers("h_nas")
		dcb.save_container_update_status("plex:latest", "plex", None, "h_nas")
		_restore_hosts()


def test_another_docker_is_changed_only_once_confirmed_and_checked_again():
	"""
	Another machine, or one that cannot be compared, is asked about first: its
	settings and schedules would apply to whatever is called the same there.
	The URL waits in the admin's pending state, tied to the message that asks,
	and is checked again on confirming: a minute later it may not answer, or be
	another host already.
	"""
	_with_hosts(HOST_FIXTURE, unreachable=())
	sent, edited, undo = _url_flow_stubs()
	answered = []
	numbers = iter(range(100, 200))

	class Sent:
		def __init__(self):
			self.message_id = next(numbers)
	dcb.send_message = lambda message="", reply_markup=None, **kw: sent.append((message, reply_markup)) or Sent()
	original_answer = dcb.answer_callback_quietly
	dcb.answer_callback_quietly = lambda call_id, text=None, show_alert=False: answered.append((text, show_alert))
	chat = dcb.get_reply_chat_id()
	press = lambda name, message, user=4405089: getattr(callbacks, name)(callback_registry.Context(
		call=MagicMock(id="q"), userId=user, chatId=chat, messageId=message, value="h_nas"))
	dcb.host_registry.probe_new_url = lambda host_id, url: False
	dcb.save_container_update_status("plex:latest", "plex", True, "h_nas")
	try:
		dcb.receive_host_url(4405089, "h_nas", "tcp://a:2375")
		first = 100
		text, markup = sent[-1]
		assert dcb.get_text("settings_host_url_other_daemon", dcb.host_alias("h_nas"), "tcp://a:2375") in text, text
		assert harness.keyboard_callbacks(markup) == ["settingsHostUrlConfirm|h_nas", "settingsHostUrlCancel|h_nas", "cerrar"]
		assert store.get("hosts")[1]["url"] == "tcp://nas:2375", "lo ha cambiado sin confirmar"

		# Asked again: the first question no longer confirms anything, and
		# certainly not the URL the second one shows.
		dcb.receive_host_url(4405089, "h_nas", "tcp://b:2375")
		press("cb_settingsHostUrlConfirm", first)
		assert store.get("hosts")[1]["url"] == "tcp://nas:2375" and answered[-1][1] is True
		# Another admin's tap only says so, and leaves the question alone.
		edits = len(edited)
		press("cb_settingsHostUrlConfirm", 101, user=999)
		assert len(edited) == edits and answered[-1][1] is True
		press("cb_settingsHostUrlConfirm", 101)
		assert store.get("hosts")[1]["url"] == "tcp://b:2375"
		assert dcb.read_container_update_status("plex:latest", "plex", "h_nas") is None, "la caché era de otra máquina"
		assert "settingsHostUrl|h_nas" in harness.keyboard_callbacks(edited[-1][1])
		# Pressed again, there is nothing pending any more.
		press("cb_settingsHostUrlConfirm", 101)
		assert answered[-1] == (dcb.alert_text(dcb.get_text("settings_host_url_expired")), True)

		# Checked again on confirming: by then it is refused, and nothing changes.
		dcb.host_registry.probe_new_url = lambda host_id, url: None
		dcb.receive_host_url(4405089, "h_nas", "tcp://otra:2375")
		assert dcb.get_text("settings_host_url_unknown_daemon", dcb.host_alias("h_nas"), "tcp://otra:2375") in sent[-1][0]

		def now_refused(host_id, url):
			raise dcb.host_registry.HostRejected("duplicate")
		dcb.host_registry.probe_new_url = now_refused
		press("cb_settingsHostUrlConfirm", 102)
		assert store.get("hosts")[1]["url"] == "tcp://b:2375"
		assert dcb.get_text("settings_host_duplicate", "tcp://otra:2375") in edited[-1][0]

		# Cancelled: nothing left to confirm.
		dcb.host_registry.probe_new_url = lambda host_id, url: None
		dcb.receive_host_url(4405089, "h_nas", "tcp://otra:2375")
		press("cb_settingsHostUrlCancel", 103)
		press("cb_settingsHostUrlConfirm", 103)
		assert store.get("hosts")[1]["url"] == "tcp://b:2375"
	finally:
		undo()
		dcb.answer_callback_quietly = original_answer
		dcb.save_container_update_status("plex:latest", "plex", None, "h_nas")
		_restore_hosts()


def test_a_refused_url_says_why_and_leaves_the_host_as_it_was():
	_with_hosts(HOST_FIXTURE, unreachable=())
	sent, _edited, undo = _url_flow_stubs()

	def unreachable(host_id, url):
		raise dcb.host_registry.HostUnavailable(host_id, "connection refused")
	try:
		for raw, probe, expected in (
				("no es una url", None, dcb.get_text("settings_host_invalid")),
				("tcp://nas:2375", "same", dcb.get_text("settings_host_url_same")),
				("tcp://apagado:2375", unreachable, dcb.get_text("settings_host_unreachable", "tcp://apagado:2375", "connection refused"))):
			if probe == "same":
				def probe(host_id, url):
					raise dcb.host_registry.HostRejected("same")
			if probe:
				dcb.host_registry.probe_new_url = probe
			dcb.receive_host_url(4405089, "h_nas", raw)
			assert expected in sent[-1][0], (raw, sent[-1][0])
			assert store.get("hosts")[1]["url"] == "tcp://nas:2375"
	finally:
		undo()
		_restore_hosts()


def test_a_host_with_a_new_url_gets_a_new_event_stream():
	"""It keeps its id, and its stream would have stayed on the old daemon."""
	_with_hosts(HOST_FIXTURE, unreachable=())
	started, stopped = [], []

	class Monitor:
		def __init__(self, host_id):
			self.host_id, self.thread, self.alias = host_id, None, host_id
		def demonio_event(self):
			started.append(self.host_id)
		def stop(self):
			stopped.append(self.host_id)

	original = (dcb.DockerEventMonitor, dcb.EventMonitorSupervisor._check_hosts)
	dcb.DockerEventMonitor = Monitor
	dcb.EventMonitorSupervisor._check_hosts = lambda self, monitors: None
	try:
		supervisor = dcb.EventMonitorSupervisor()
		supervisor.reconcile()
		assert sorted(started) == ["h_local", "h_nas"] and not stopped
		supervisor.reconcile()
		assert len(started) == 2, "sin cambios no se reinicia nada"
		dcb.host_registry.change_url("h_nas", "tcp://192.168.1.20:2375")
		supervisor.reconcile()
		assert stopped == ["h_nas"] and started.count("h_nas") == 2, (started, stopped)
	finally:
		dcb.DockerEventMonitor, dcb.EventMonitorSupervisor._check_hosts = original
		_restore_hosts()


def test_a_pass_that_decided_something_is_no_longer_the_first():
	"""
	Waiting for the cache to have an entry left an install whose containers
	were all ignored cold for good: the first update after one came back was
	saved as announced without a word. A pass that could decide nothing —every
	pull failing— is still the first.
	"""
	_with_hosts([HOST_FIXTURE[0]], unreachable=())
	ignored = _container("proxy", "running")
	failing = _container("plex", "running")
	failing.image.id = "sha256:old"
	owner = MagicMock()
	owner.client.api.pull.side_effect = Exception("429 Too Many Requests")
	try:
		store.set_container_update_mode("h_local", "proxy", "ignore")
		monitor = dcb.DockerUpdateMonitor()
		monitor._check_host(HOST_FIXTURE[0], owner, True, [failing])
		assert monitor._decided == 0, "un pull fallido no es una decisión"
		monitor._check_host(HOST_FIXTURE[0], owner, True, [ignored])
		assert monitor._decided == 1
	finally:
		store.forget_host_containers("h_local")
		_restore_hosts()


def test_extended_messages_say_each_automatic_update_right_before_it():
	"""
	All of them up front, and for one the batch then skipped: it read as
	"updating" for something that never was.
	"""
	_with_hosts([HOST_FIXTURE[0]], unreachable=())
	a, b, done = (_container(n, "running") for n in ("a", "b", "done"))
	events, counted = [], []
	everyone = {c.name: c for c in (a, b, done)}
	original = (dcb.find_live_container, dcb.runs_latest_image, dcb.update_containers,
				dcb.auto_update_send, dcb.count_usage)
	dcb.find_live_container = lambda ref, name: (dcb.manager("h_local"), everyone[name])
	dcb.runs_latest_image = lambda ref, name: name == "done"
	dcb.update_containers = lambda targets, **kw: events.append(("update", [n for _, n in targets]))
	dcb.auto_update_send = lambda message: events.append(("said", message.split("<b>")[-1].split("</b>")[0]))
	dcb.count_usage = counted.append
	was = store.get("bot.extended_messages")
	try:
		for name in everyone:
			store.set_container_update_mode("h_local", name, "auto")
		store.set("bot.extended_messages", True)
		dcb.DockerUpdateMonitor()._auto_update([("h_local", dcb.make_ref("h_local", "abc12"), n, None)
												for n in ("a", "done", "b")])
		assert events == [("said", "a"), ("update", ["a"]), ("said", "b"), ("update", ["b"])], events
		assert counted == ["auto_bot_update", "auto_bot_update"], "contó lo que ya estaba al día"
	finally:
		(dcb.find_live_container, dcb.runs_latest_image, dcb.update_containers,
			dcb.auto_update_send, dcb.count_usage) = original
		store.set("bot.extended_messages", was)
		store.forget_host_containers("h_local")
		_restore_hosts()


def test_what_might_be_the_bot_rotates_past_the_refused_auto():
	"""
	Every tap proposed "update on its own", which is refused there, and "do
	not check" could never be reached.
	"""
	_with_hosts([HOST_FIXTURE[0]], unreachable=())
	original = dcb.own_container
	dcb.own_container = lambda: None
	image = "dgongut/docker-controller-bot:latest"
	try:
		assert dcb.next_update_mode("h_local", None, image) == "ignore"
		assert dcb.next_update_mode("h_local", "ignore", image) is None
		assert dcb.next_update_mode("h_local", None, "plex:latest") == "auto"
		bot = _container("dcb", "running", image=image)
		data = _container_list(bot)
		assert harness.keyboard_callbacks(dcb.build_settings_containers_list(data)[1])[0] == "ctrToggle|h_local|0|i"
	finally:
		dcb.own_container = original
		_restore_hosts()


def test_info_text_and_buttons_agree_after_a_tap_and_the_name_follows_the_container():
	"""
	The text kept offering the update the button no longer did. And the
	reference the buttons were repainted with was not under the message's
	name, so after one more recreation the next press said it did not exist.
	"""
	_with_hosts([HOST_FIXTURE[0]], unreachable=())
	plex = _container("plex", "running", image="plex:latest")
	owner = dcb.manager("h_local")
	ref = dcb.make_ref("h_local", "new12")
	edited, answered = [], []
	original = (dcb.find_container, dcb.edit_message_text, dcb.answer_callback_quietly)
	dcb.find_container = lambda reference: (owner, plex)
	dcb.edit_message_text = lambda text, chat_id, message_id, reply_markup=None, **kw: edited.append((text, reply_markup))
	dcb.answer_callback_quietly = lambda call_id, text=None, show_alert=False: answered.append(text)
	try:
		dcb.save_container_update_status("plex:latest", "plex", True, "h_local", ("1.0", "2.0"))
		dcb.write_cache_item(dcb._info_key(1, 2), _info(has_update=True, update_versions=("1.0", "2.0")))
		callbacks.cb_infoSetUpdates(callback_registry.Context(
			call=MagicMock(id="q"), chatId=1, messageId=2, containerId=ref, containerName="plex", value="i"))
		text, markup = edited[-1]
		assert i18n.get_text("info_update_available") not in text, "el texto sigue ofreciendo la actualización"
		assert f"confirmUpdate|{ref}" not in harness.keyboard_callbacks(markup)
		assert dcb.load_container_name(1, 2, ref) == "plex", "la referencia nueva no está bajo el nombre"
		callbacks.cb_cerrar(callback_registry.Context(call=MagicMock(id="q"), chatId=1, messageId=2))
		assert dcb.read_cache_item(dcb._info_key(1, 2)) is None
	finally:
		dcb.find_container, dcb.edit_message_text, dcb.answer_callback_quietly = original
		store.forget_host_containers("h_local")
		dcb.save_container_update_status("plex:latest", "plex", None, "h_local")
		_restore_hosts()


def test_what_info_gathered_draws_the_same_after_being_kept():
	"""It goes through the cache as JSON: tuples come back as lists."""
	info = _info(has_update=True, update_versions=("1.0", "2.0"), schedules=[("noche", "0 4 * * *")],
				 networks=[("bridge", "172.17.0.2")], ports=["8080 → 80/tcp"], mounts=[("data", "/data", True)],
				 last_check_at=time.time() - 600, stats={"cpu": 1.5, "memory": 1024, "memory_limit": 4096})
	kept = json.loads(json.dumps(info))
	assert formatting.render_container_info(kept) == formatting.render_container_info(info)


def test_a_tap_on_a_container_gone_or_labelled_since_the_list_stores_nothing():
	"""
	The list can be open a while. A tap stored a setting for a container
	removed since —and its cleanup announced it a month later—, or one a label
	overrode, while the button said otherwise.
	"""
	_with_hosts([HOST_FIXTURE[0]], unreachable=())
	plex, gone = _container("plex", "running"), _container("gone", "running")
	data = _container_list(plex, gone)
	live = {"plex": plex}
	original = dcb.DockerManager.container_named
	dcb.DockerManager.container_named = lambda self, name: live.get(name)
	try:
		refused = dcb.toggle_in_container_list(data, 1, "auto")
		assert refused and "<" not in refused and "gone" in refused, refused
		relabelled = _container("plex", "running")
		relabelled.labels = {dcb.LABEL_IGNORE_CHECK_UPDATES: ""}
		live["plex"] = relabelled
		assert dcb.toggle_in_container_list(data, 0, "auto") == dcb.get_text(
			"container_updates_by_label", dcb.LABEL_IGNORE_CHECK_UPDATES)
		assert store.container_settings() == {}
		labels = harness.keyboard_labels(dcb.build_settings_containers_list(data)[1])
		assert labels[0] == "🏷️🚫 plex", "el botón no enseña lo que hay ahora"
	finally:
		dcb.DockerManager.container_named = original
		_restore_hosts()


def test_a_host_paused_since_the_picker_is_not_asked_for_its_list():
	"""The pause promises it is left alone, and over ssh a list is a process kept open."""
	_with_hosts(HOST_FIXTURE, unreachable=())
	shown, listed = [], []
	original = (dcb.show_settings_containers, dcb.show_settings_containers_list)
	dcb.show_settings_containers = lambda chat_id, message_id, kind="updates": shown.append("picker")
	dcb.show_settings_containers_list = lambda *a, **kw: listed.append(a)
	try:
		dcb.host_registry.set_paused("h_nas", True)
		callbacks.cb_ctrHost(callback_registry.Context(call=MagicMock(id="q"), chatId=1, messageId=2,
													   field="updates", value="h_nas"))
		assert shown == ["picker"] and listed == []
	finally:
		dcb.show_settings_containers, dcb.show_settings_containers_list = original
		_restore_hosts()


def test_going_back_to_the_update_settings_retires_the_list():
	"""A tap still on its way landed on the list and painted its keyboard under another screen."""
	_with_hosts([HOST_FIXTURE[0]], unreachable=())
	original = dcb.render_settings
	dcb.render_settings = lambda *a, **kw: None
	try:
		dcb.save_container_list(1, 2, _container_list(_container("plex", "running")))
		callbacks.cb_settingsUpdates(callback_registry.Context(call=MagicMock(id="q"), chatId=1, messageId=2))
		assert dcb.load_container_list(1, 2, "h_local") is None
	finally:
		dcb.render_settings = original
		_restore_hosts()


def test_settings_forgotten_for_being_gone_take_their_cache_and_are_said_in_pieces():
	_with_hosts([HOST_FIXTURE[0]], unreachable=())
	sent = []
	original = dcb.send_message_to_notification_channel
	dcb.send_message_to_notification_channel = lambda message=None, **kw: sent.append(message)
	month = dcb.CONTAINER_SETTINGS_GRACE_DAYS * 24 * 60 * 60
	names = [f"servicio-con-un-nombre-largo-{i:03d}" for i in range(220)]
	try:
		for name in names:
			store.set_container_update_mode("h_local", name, "auto")
		dcb.save_container_update_status("x:latest", names[0], True, "h_local")
		sections = [(HOST_FIXTURE[0], None, [_container("plex", "running")])]
		dcb.forget_gone_container_settings(sections, now=0)
		assert len(dcb.forget_gone_container_settings(sections, now=month)) == 220
		assert dcb.read_container_update_status("x:latest", names[0], "h_local") is None
		assert len(sent) > 1 and all(len(piece) <= 4096 for piece in sent), [len(p) for p in sent]
		assert all(any(name in piece for piece in sent) for name in names)
	finally:
		dcb.send_message_to_notification_channel = original
		store.forget_host_containers("h_local")
		store.state_set("containers_absent", {})
		_restore_hosts()


def test_an_event_monitor_moved_to_another_url_starts_from_now_there():
	"""
	Before the supervisor replaced it, it asked the new daemon for everything
	after the old one's last event, and its last minutes came out as news.
	"""
	_with_hosts(HOST_FIXTURE, unreachable=())
	asked = []

	class Client:
		def events(self, decode=True, since=None, filters=None):
			asked.append(since)
			return iter(())
	original = (dcb.host_registry.client, dcb._keep_alive)
	dcb.host_registry.client = lambda host_id: Client()
	dcb._keep_alive = lambda stream: None
	try:
		monitor = dcb.DockerEventMonitor("h_nas")
		monitor._last_event_ns = int(time.time() - 100) * 1_000_000_000
		monitor.detectar_eventos_contenedores()
		assert asked[-1] is not None, "en la misma URL sí recupera lo que se perdió"
		monitor._last_event_ns = int(time.time() - 100) * 1_000_000_000
		dcb.host_registry.change_url("h_nas", "tcp://192.168.1.20:2375")
		monitor.detectar_eventos_contenedores()
		assert asked[-1] is None, "ha pedido al Docker nuevo los eventos del viejo"
	finally:
		dcb.host_registry.client, dcb._keep_alive = original
		_restore_hosts()


def test_an_edited_text_never_gets_a_link_preview():
	"""An /info repainted from its button grew a GitHub card under it."""
	calls = []
	original = dcb.bot
	dcb.bot = MagicMock()
	dcb.bot.edit_message_text = lambda *a, **kw: calls.append(kw)
	try:
		dcb._edit_message_text_direct(1, 2, "<a href='https://github.com/x'>x</a>", "html", None)
		assert calls[0]["link_preview_options"].is_disabled is True, calls
	finally:
		dcb.bot = original


def test_a_tap_that_waited_on_the_daemon_does_not_bring_back_a_list_left_meanwhile():
	"""
	Back, or another page, pressed while a tap asked the daemon: the tap then
	saved its own copy over it and painted the list back on the message.
	"""
	_with_hosts([HOST_FIXTURE[0]], unreachable=())
	plex = _container("plex", "running")
	repainted, answered = [], []
	original = (dcb.DockerManager.container_named, dcb.render_settings,
				dcb.edit_message_reply_markup_sync, dcb.answer_callback_quietly)
	dcb.render_settings = lambda *a, **kw: None
	dcb.edit_message_reply_markup_sync = lambda chat_id, message_id, reply_markup=None: repainted.append(reply_markup)
	dcb.answer_callback_quietly = lambda call_id, text=None, show_alert=False: answered.append((text, show_alert))
	press = lambda name, **fields: getattr(callbacks, name)(callback_registry.Context(
		call=MagicMock(id="q"), chatId=1, messageId=2, **fields))
	try:
		def back_meanwhile(self, name):
			press("cb_settingsUpdates")
			return plex
		dcb.DockerManager.container_named = back_meanwhile
		dcb.save_container_list(1, 2, _container_list(plex))
		press("cb_ctrToggle", field="h_local", containerIdx="0", value="a")
		assert dcb.load_container_list(1, 2, "h_local") is None, "ha vuelto a guardar la lista"
		assert repainted == [] and answered[-1][1] is True

		big = _container_list(*[_container(f"c{i:03d}", "running") for i in range(120)])
		dcb.save_container_list(1, 2, big)

		def page_meanwhile(self, name):
			press("cb_ctrPage", field="h_local", value="1")
			return big["items"] and _container(name, "running")
		dcb.DockerManager.container_named = page_meanwhile
		press("cb_ctrToggle", field="h_local", containerIdx="0", value="a")
		assert dcb.load_container_list(1, 2, "h_local")["page"] == 1, "la página volvió atrás"
	finally:
		(dcb.DockerManager.container_named, dcb.render_settings,
			dcb.edit_message_reply_markup_sync, dcb.answer_callback_quietly) = original
		dcb.clear_container_list(1, 2)
		store.forget_host_containers("h_local")
		_restore_hosts()


def test_a_repainted_info_says_the_versions_and_last_check_there_are_now():
	"""/info opened before the check found 1.0 → 2.0 said there was an update, but not which."""
	_with_hosts([HOST_FIXTURE[0]], unreachable=())
	plex = _container("plex", "running", image="plex:latest")
	edited = []
	original = (dcb.edit_message_text, dcb.answer_callback_quietly)
	dcb.edit_message_text = lambda text, chat_id, message_id, reply_markup=None, **kw: edited.append(text)
	dcb.answer_callback_quietly = lambda *a, **kw: None
	try:
		dcb.write_cache_item(dcb._info_key(1, 2), _info(last_check_at=time.time() - 99999))
		dcb.save_container_update_status("plex:latest", "plex", True, "h_local", ("1.0", "2.0"))
		dcb.repaint_info("q", 1, 2, dcb.make_ref("h_local", "abc12"), found=(dcb.manager("h_local"), plex))
		assert "2.0" in edited[-1] and i18n.get_text("info_update_available") in edited[-1], edited[-1]
		assert dcb.human_duration(99999) not in edited[-1], "sigue la última comprobación de antes"
	finally:
		dcb.edit_message_text, dcb.answer_callback_quietly = original
		dcb.save_container_update_status("plex:latest", "plex", None, "h_local")
		dcb.clear_info_cache(1, 2)
		_restore_hosts()


def _press_with_the_name_not_cached(data, owner_for, named=None, message_id=9876, alerts=None, manager=None,
									drawn_at=None):
	"""
	Presses `data` through the dispatcher on a message with no names saved,
	`owner_for(ref)` standing in for manager_for and `named` for what the
	host finds by name (or `manager` for the whole host). Returns what was
	sent, what was deleted and which queries were answered; the alerts go
	to `alerts`. The message was sent at `drawn_at`, by default just now.
	"""
	# The same message, pressed again and again in no time.
	dcb._left_messages.clear()
	admin = int(str(dcb.TELEGRAM_ADMIN).split(",")[0])
	sent, deleted, answers = [], [], []
	alerts = [] if alerts is None else alerts
	original = (dcb.manager_for, dcb.manager, dcb.send_message, dcb.delete_message,
				dcb.close_multi_action_menu, dcb.answer_callback_quietly, dcb.edit_message_reply_markup_sync)
	dcb.manager_for = owner_for
	dcb.manager = manager or (lambda host_id=None: types.SimpleNamespace(container_named=lambda name: named))
	dcb.send_message = lambda message="", **kw: sent.append(message)
	dcb.delete_message = lambda *a, **kw: deleted.append(a)
	dcb.close_multi_action_menu = lambda *a, **kw: deleted.append(a)

	def answer(call_id, text=None, show_alert=False):
		answers.append(call_id)
		if text:
			alerts.append(text)
	dcb.answer_callback_quietly = answer
	dcb.edit_message_reply_markup_sync = lambda *a, **kw: None
	press = MagicMock()
	press.data, press.id = data, "q1"
	press.message.id = press.message.message_id = message_id
	press.message.chat.id, press.message.chat.type = admin, "private"
	press.message.date, press.message.edit_date = drawn_at or int(time.time()), None
	press.from_user.id, press.from_user.username = admin, "test"
	try:
		dcb.button_controller(press)
	finally:
		(dcb.manager_for, dcb.manager, dcb.send_message, dcb.delete_message,
		 dcb.close_multi_action_menu, dcb.answer_callback_quietly, dcb.edit_message_reply_markup_sync) = original
	return sent, deleted, answers


def _owner_whose_lookup(fails_with=None, finds=None):
	def lookup(container_id):
		if finds is not None:
			return finds
		raise fails_with
	return lambda ref: types.SimpleNamespace(client=types.SimpleNamespace(containers=types.SimpleNamespace(get=lookup)))


def test_a_button_on_a_host_that_does_not_answer_says_so_and_keeps_its_message():
	"""
	With the name not cached, the host down was taken for a container that
	does not exist: the reply named its id instead, and the message went.

	Down before the bot reaches it, or down under a client it already had
	—a timeout from the lookup itself, the common case—, it is the same.
	"""
	import host_registry
	import requests
	local = dcb.host_registry.local_host_id()

	def unreachable(ref):
		raise host_registry.HostUnavailable(dcb.ref_host(ref), "connection refused")
	dropped = _owner_whose_lookup(requests.exceptions.ConnectionError("connection aborted"))
	for owner_for, reason in ((unreachable, "connection refused"), (dropped, "connection aborted")):
		# One that the dispatcher answers before running, and one that
		# answers itself: answered once either way.
		for data in (f"logs|{local}:fffff", f"infoSetUpdates|a|{local}:fffff"):
			sent, deleted, answers = _press_with_the_name_not_cached(data, owner_for)
			assert sent and reason in sent[-1] and "fffff" not in sent[-1], (data, sent)
			assert deleted == [], f"{data}: ha borrado el mensaje"
			assert answers == ["q1"], (data, answers)


def test_a_button_on_a_container_that_is_gone_still_says_so():
	"""The host answering that it is not there is what "no existe" means."""
	import docker
	local = dcb.host_registry.local_host_id()
	sent, deleted, answers = _press_with_the_name_not_cached(
		f"logs|{local}:fffff", _owner_whose_lookup(docker.errors.NotFound("No such container")))
	assert sent and sent[-1] == dcb.get_text("error_invalid_selection"), sent
	assert deleted, "el menú tenía que cerrarse"
	assert answers == ["q1"], answers


def test_an_update_list_older_than_its_names_still_finds_a_recreated_container():
	"""
	The names saved with a list go a week after they are written; the list
	itself lasts while someone uses it. Past that week, a toggle for a
	container recreated since —compose, Watchtower— asked the host for the
	old id, was told it did not exist, and deleted the whole list. The list
	still says the name, and by name the host finds the new one.
	"""
	import docker
	local = dcb.host_registry.local_host_id()
	admin = int(str(dcb.TELEGRAM_ADMIN).split(",")[0])
	old = dcb.make_ref(local, "dead0")
	dcb.save_update_data(admin, 9877, [[old, "plex"]], set())
	try:
		sent, deleted, answers = _press_with_the_name_not_cached(
			f"toggleUpdate|{old}", _owner_whose_lookup(docker.errors.NotFound("No such container")),
			named=types.SimpleNamespace(id="beef0" + "0" * 59, name="plex"), message_id=9877)
		assert deleted == [] and sent == [], (deleted, sent)
		assert dcb.load_update_data(admin, 9877)[1] == {old}, "no ha marcado el contenedor"
		assert answers == ["q1"], answers
	finally:
		dcb.clear_update_data(admin, 9877)


def test_ticking_a_container_asks_nothing_of_its_host():
	"""
	It only marks it in the list. Looked for first, over ssh it took so long
	that updating what was ticked, pressed after unticking one, went before:
	and that one was updated too. One that is gone is said when updating.
	"""
	local = dcb.host_registry.local_host_id()
	admin = int(str(dcb.TELEGRAM_ADMIN).split(",")[0])
	plex, sonarr = dcb.make_ref(local, "aaaa1"), dcb.make_ref(local, "bbbb1")
	dcb.save_update_data(admin, 9878, [[plex, "plex"], [sonarr, "sonarr"]], {plex}, at_once=False)
	try:
		for ticked in ({plex, sonarr}, {plex}):
			sent, deleted, answers = _press_with_the_name_not_cached(
				f"toggleUpdate|{sonarr}", _owner_whose_lookup(AssertionError("se ha preguntado a Docker")), message_id=9878)
			assert deleted == [] and sent == [] and answers == ["q1"], (deleted, sent, answers)
			assert dcb.load_update_data(admin, 9878)[1] == ticked
	finally:
		dcb.clear_update_data(admin, 9878)


def test_a_gone_container_is_not_found_again_by_its_id_prefix():
	"""
	A reference carries five characters of the id, which a container created
	since can share. Not found by its name, the container is gone: looked for
	again by that prefix, the press —a stop, a delete— landed on the other
	one. And a prefix two containers share says nothing about the host.
	"""
	import docker
	local = dcb.host_registry.local_host_id()
	admin = int(str(dcb.TELEGRAM_ADMIN).split(",")[0])
	ref = dcb.make_ref(local, "ff2e3")
	dcb.save_update_data(admin, 9879, [[ref, "c371"]], set())
	acted = []
	original = dcb.logs
	dcb.logs = lambda *a, **k: acted.append(a)
	try:
		for data in (f"infoSetUpdates|a|{ref}", f"logs|{ref}"):
			alerts = []
			sent, deleted, answers = _press_with_the_name_not_cached(
				data, _owner_whose_lookup(finds=types.SimpleNamespace(name="c1015")),
				named=None, message_id=9879, alerts=alerts)
			assert acted == [] and dcb.load_update_data(admin, 9879)[1] == set(), (data, acted)
			assert "c1015" not in "".join(sent + alerts) and "c371" in "".join(sent + alerts), (data, sent, alerts)
			assert answers == ["q1"], (data, answers)
		import requests
		response = requests.Response()
		response.status_code, response.reason, response.url = 400, "Bad Request", "http+docker://localhost/containers/ff2e3/json"
		ambiguous = docker.errors.APIError("multiple IDs found with provided prefix", response=response)
		before = dcb.manager_for
		dcb.manager_for = _owner_whose_lookup(ambiguous)
		try:
			assert dcb.name_by_reference(ref, int(time.time())) == (None, None)
		finally:
			dcb.manager_for = before
	finally:
		dcb.logs = original
		dcb.clear_update_data(admin, 9879)


def test_a_button_with_no_name_does_not_act_on_a_container_created_after_it():
	"""
	A confirmation keeps no names: its button says the host and five
	characters of the ID, and nothing else. With the container it meant
	recreated since, another whose ID starts the same was what the prefix
	found, and the delete landed on it. One created after the message cannot
	be the button's, so the button's is gone; one already there when it was
	sent still answers.
	"""
	from datetime import datetime, timezone
	local = dcb.host_registry.local_host_id()
	ref = dcb.make_ref(local, "ff2e3")
	sent_at = int(time.time()) - 3600
	for name, created, acts in (("c1015", sent_at + 60, False), ("plex", sent_at - 60, True)):
		stamp = datetime.fromtimestamp(created, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.123456789Z")
		found = types.SimpleNamespace(id="ff2e3" + "1" * 59, name=name, attrs={"Created": stamp})
		removed = []

		def owner_for(r):
			return types.SimpleNamespace(
				client=types.SimpleNamespace(containers=types.SimpleNamespace(get=lambda cid: found)),
				delete=lambda container_id, container_name: removed.append(container_name) or "")
		sent, deleted, answers = _press_with_the_name_not_cached(
			f"delete|{ref}", owner_for, named=found, drawn_at=sent_at)
		if acts:
			assert removed == ["plex"], (name, removed, sent)
		else:
			assert removed == [] and "c1015" not in "".join(sent), (removed, sent)
			assert sent and sent[-1] == dcb.get_text("error_invalid_selection"), sent
		assert answers == ["q1"], (name, answers)


def test_a_known_name_on_a_host_that_does_not_answer_is_answered_once():
	"""
	The name known —here from the list itself—, the host is asked for it by
	name, and does not answer: said so, the message kept, the press answered
	once whether or not the dispatcher had answered it already.
	"""
	import host_registry
	local = dcb.host_registry.local_host_id()
	admin = int(str(dcb.TELEGRAM_ADMIN).split(",")[0])
	ref = dcb.make_ref(local, "dead0")
	dcb.save_update_data(admin, 9880, [[ref, "plex"]], set())

	def unreachable(host_id=None):
		raise host_registry.HostUnavailable(host_id or local, "connection refused")
	try:
		for data in (f"logs|{ref}", f"infoSetUpdates|a|{ref}"):
			sent, deleted, answers = _press_with_the_name_not_cached(
				data, _owner_whose_lookup(AssertionError("asked by id")), message_id=9880, manager=unreachable)
			assert sent and "connection refused" in sent[-1], (data, sent)
			assert deleted == [], data
			assert answers == ["q1"], (data, answers)
	finally:
		dcb.clear_update_data(admin, 9880)


def test_unraid_is_told_about_an_update_once_it_went_through():
	"""
	Only a container that was actually updated, and the bot itself when it
	comes back from updating: it goes down before it could say so.
	"""
	told = []

	class Owner:
		host_id = "h_local"

		def __init__(self, works):
			self.works = works
			# Outside any Compose project, so there are no dependents to restart.
			self.client = MagicMock()
			self.client.containers.get.return_value.labels = {}

		def update(self, **kw):
			return i18n.get_text("updated_container" if self.works else "error_updating_container", "nginx")

	original = dcb.manager, dcb.tell_unraid_updated
	dcb.tell_unraid_updated = lambda owner, container: told.append((owner.host_id, container))
	try:
		ref = dcb.make_ref("h_local", "abcde")
		dcb.manager = lambda host_id=None: Owner(True)
		dcb.perform_container_update(ref, "nginx", send_fn=lambda msg: None)
		assert len(told) == 1, told
		told.clear()
		dcb.manager = lambda host_id=None: Owner(False)
		dcb.perform_container_update(ref, "nginx", send_fn=lambda msg: None)
		assert told == [], told
	finally:
		dcb.manager, dcb.tell_unraid_updated = original

	local = MagicMock()
	local.host_id = "h_local"
	stubs = {"get_container_id_by_name": lambda name: "f" * 64, "local_manager": lambda: local,
			 "own_container_name": lambda: "docker-controller-bot", "stop_container": lambda container: None,
			 "send_message": lambda **kw: None, "tell_unraid_updated": lambda owner, container: told.append((owner, container))}
	saved = {name: getattr(dcb, name) for name in stubs}
	for name, stub in stubs.items():
		setattr(dcb, name, stub)
	updater = local.client.containers.get.return_value
	try:
		updater.attrs = {"State": {"ExitCode": 0}}
		dcb.delete_updater()
		assert told == [(local, local.client.containers.get.return_value)], told
		assert local.client.containers.get.call_args.args == ("docker-controller-bot",)

		# Brought back after one that failed, it said it had been updated.
		told.clear()
		said = []
		dcb.send_message = lambda message=None, **kw: said.append(message)
		updater.logs.return_value = b"Could not pull the image\n"
		for code, ok in ((0, True), (1, False)):
			updater.attrs = {"State": {"ExitCode": code}}
			dcb.delete_updater()
			assert said[-1].startswith(i18n.get_text("updated_one" if ok else "updated_one_failed")), said
			assert ("Could not pull the image" in said[-1]) != ok and len(told) == 1, (said, told)
	finally:
		for name, value in saved.items():
			setattr(dcb, name, value)


# ---------------------------------------------------------------------------
# A command opened from /start: on the same message, and with the way back
# ---------------------------------------------------------------------------

def _queue_recorder():
	"""Stands in for the message queue, noting what would reach Telegram."""
	calls = []

	def add_message(func, *args, **kwargs):
		if func.__name__ in ("_paint_over_direct", "_open_screen_direct", "_repaint_direct"):
			# An edit like any other, from here.
			func = dcb._edit_message_text_direct
		calls.append((func.__name__, args))
		if func.__name__ == "_send_message_direct":
			return MagicMock(message_id=500 + len(calls))
		if func.__name__ == "_edit_message_text_direct":
			return MagicMock(message_id=args[1])
		return None
	return calls, add_message


def _press_as_admin(data, message_id):
	admin = int(str(dcb.TELEGRAM_ADMIN).split(",")[0])
	press = MagicMock()
	press.data, press.id = data, "q"
	press.from_user.id, press.from_user.username = admin, "test"
	press.message.id = press.message.message_id = message_id
	press.message.chat.id, press.message.chat.type = admin, "private"
	press.message.chat.is_forum = False
	# A mock is not telebot's CallbackQuery, so the reply context reads the
	# chat from the press itself.
	press.chat.id, press.chat.is_forum = admin, False
	press.message.date, press.message.edit_date = int(time.time()), None
	dcb.button_controller(press)
	return admin


def _nav(markup):
	return [button.callback_data for button in markup.keyboard[-1]]


def _unfolded(text):
	"""The parts of a text that are shown unfolded, by what they say folded."""
	return re.findall(r"<details open><summary>(.*?)</summary>", text)


def test_a_command_from_start_is_painted_on_the_menu_and_goes_back_to_it():
	"""
	Pressing a command in /start deleted the menu and sent the command's own,
	which only closed: getting to the next command meant /start again.
	"""
	_with_hosts(HOST_FIXTURE, unreachable=())
	calls, add_message = _queue_recorder()
	original = dcb.message_queue.add_message
	dcb.message_queue.add_message = add_message
	try:
		admin = _press_as_admin("startCommand|prune", 700)
		kinds = [name for name, _ in calls]
		assert "_delete_message_direct" not in kinds, kinds
		assert "_send_message_direct" not in kinds, kinds
		edits = [args for name, args in calls if name == "_edit_message_text_direct"]
		assert len(edits) == 1 and edits[0][:2] == (admin, 700), edits
		assert _nav(edits[0][4]) == ["startCategory|system", "cerrar"], _nav(edits[0][4])
		assert dcb.start_origin(admin, 700) == "system"

		# The next screen of the command is an edit of its own, and goes back
		# one screen, to the choice of host: with the Back of /start it went
		# past it, and the wrong machine picked meant starting over.
		calls.clear()
		_press_as_admin(f"pruneHost|{HOST_FIXTURE[0]['id']}", 700)
		edits = [args for name, args in calls if name == "_edit_message_text_direct"]
		assert edits and _nav(edits[-1][4]) == ["pruneHosts", "cerrar"], calls
		assert dcb.start_origin(admin, 700) == "system"

		# From the choice of host, which is the first of the command, to /start.
		calls.clear()
		_press_as_admin("pruneHosts", 700)
		edits = [args for name, args in calls if name == "_edit_message_text_direct"]
		assert edits and _nav(edits[-1][4]) == ["startCategory|system", "cerrar"], calls
		assert f"pruneHost|{HOST_FIXTURE[0]['id']}" in harness.keyboard_callbacks(edits[-1][4])

		# And going back forgets where it came from: only its category is left
		# unfolded, as it was.
		calls.clear()
		_press_as_admin("startCategory|system", 700)
		assert dcb.start_origin(admin, 700) is None
		edits = [args for name, args in calls if name == "_edit_message_text_direct"]
		assert _nav(edits[-1][4]) == ["startCommand|settings", "cerrar"], _nav(edits[-1][4])
		assert _unfolded(edits[-1][2]) == [dcb.get_text("start_cat_system")], edits[-1][2]
	finally:
		dcb.message_queue.add_message = original
		dcb.clear_start_origin(int(str(dcb.TELEGRAM_ADMIN).split(",")[0]), 700)
		_restore_hosts()


def test_settings_from_start_go_back_to_the_first_screen():
	calls, add_message = _queue_recorder()
	original = dcb.message_queue.add_message
	dcb.message_queue.add_message = add_message
	try:
		admin = _press_as_admin("startCommand|settings", 701)
		edits = [args for name, args in calls if name == "_edit_message_text_direct"]
		assert len(edits) == 1 and _nav(edits[0][4]) == ["startMenu", "cerrar"], calls
		# A screen with a Back of its own keeps it, and only it.
		calls.clear()
		_press_as_admin("settingsUpdates", 701)
		edits = [args for name, args in calls if name == "_edit_message_text_direct"]
		assert _nav(edits[-1][4]) == ["settings", "cerrar"], _nav(edits[-1][4])
	finally:
		dcb.message_queue.add_message = original
		dcb.clear_start_origin(int(str(dcb.TELEGRAM_ADMIN).split(",")[0]), 701)


def test_a_command_that_only_says_something_leaves_the_menu_where_it_was():
	"""Nothing to start, from the menu: said below, and the menu neither deleted nor painted over."""
	calls, add_message = _queue_recorder()
	original = dcb.message_queue.add_message, dcb.COMMAND_ACTIONS["/version"]
	dcb.message_queue.add_message = add_message
	dcb.COMMAND_ACTIONS["/version"] = lambda **kw: dcb.send_message(message="nada que iniciar")
	try:
		admin = _press_as_admin("startCommand|version", 702)
		kinds = [name for name, _ in calls]
		assert kinds == ["_send_message_direct"], kinds
		assert dcb.start_origin(admin, 702) is None
	finally:
		dcb.message_queue.add_message, dcb.COMMAND_ACTIONS["/version"] = original


def _typed(text):
	"""What reaches Telegram when the administrator types `text`."""
	calls, add_message = _queue_recorder()
	original = dcb.message_queue.add_message
	dcb.message_queue.add_message = add_message
	try:
		_type_command(text, None, None, None)
	finally:
		dcb.message_queue.add_message = original
	return [args for name, args in calls if name == "_send_message_direct"]


def test_a_typed_command_goes_back_to_its_screen_of_start():
	"""
	Only what /start opened went back to it: /prune typed just closed, and so
	did /list, with the menu one command away and no button to reach it.
	"""
	_with_hosts(HOST_FIXTURE, unreachable=())
	admin = int(str(dcb.TELEGRAM_ADMIN).split(",")[0])
	try:
		sends = _typed("/prune")
		assert len(sends) == 1 and _nav(sends[0][2]) == ["startCategory|system", "cerrar"], sends
		# What is painted on it afterwards keeps the way back too.
		assert any(dcb.start_origin(admin, 500 + n) == "system" for n in range(1, 6))
		sends = _typed("/list")
		assert _nav(sends[-1][2]) == ["startCategory|containers", "cerrar"], sends
		# Settings is on the first screen, and already went back to it.
		sends = _typed("/settings")
		assert _nav(sends[0][2])[0] == "startMenu", sends
	finally:
		_restore_hosts()


def test_start_typed_has_no_way_back_to_itself():
	sends = _typed("/start")
	assert len(sends) == 1
	assert all(b.callback_data != "startMenu" for row in sends[0][2].keyboard for b in row)


def test_a_bare_menu_sent_by_the_bot_itself_has_no_way_back():
	"""Outside a command —nobody typed or pressed— a menu is as it was."""
	_with_hosts(HOST_FIXTURE, unreachable=())
	calls, add_message = _queue_recorder()
	original = dcb.message_queue.add_message
	dcb.message_queue.add_message = add_message
	try:
		dcb.send_prune_menu()
		sends = [args for name, args in calls if name == "_send_message_direct"]
		assert len(sends) == 1 and _nav(sends[0][2]) == ["cerrar"], calls
	finally:
		dcb.message_queue.add_message = original
		_restore_hosts()


def test_what_replaces_a_menu_from_start_keeps_the_way_back():
	"""
	A press that leaves its message for another —a task of /schedule, a
	confirmation— lost the way back with the message it was noted against.
	"""
	task = dcb.schedule_manager.add({"name": "sustituye", "cron": "@daily", "action": "mute", "minutes": 5})
	calls, add_message = _queue_recorder()
	original = dcb.message_queue.add_message
	dcb.message_queue.add_message = add_message
	admin = int(str(dcb.TELEGRAM_ADMIN).split(",")[0])
	try:
		dcb.set_start_origin(admin, 703, "automation")
		_press_as_admin(f"schedOpen|{task['id']}", 703)
		assert dcb.start_origin(admin, 703) == "automation"
		(name, args), = calls
		assert name == "_edit_message_text_direct" and args[1] == 703, calls
		# The task has a Back of its own, to the menu of /schedule, and it
		# is that menu that goes back to /start.
		assert _nav(args[4]) == ["schedMenu", "cerrar"], _nav(args[4])
		# Nothing is left pending for whoever is handled next on this thread.
		assert dcb.pending_start_origin() is None
	finally:
		dcb.message_queue.add_message = original
		for task in dcb.schedule_manager.all():
			if task["name"] == "sustituye":
				dcb.schedule_manager.delete(task["id"])


def test_back_from_info_goes_to_the_list_of_containers():
	"""
	A container's /info only closed: no way back typed as /info, and from
	/start the Back of /start, past the list it was picked from.
	"""
	sent = []
	original = (dcb.send_picker, dcb.delete_message)
	dcb.send_picker = lambda action: sent.append((action, dcb.pending_start_origin()))
	dcb.delete_message = lambda *a, **k: None
	admin = int(str(dcb.TELEGRAM_ADMIN).split(",")[0])
	try:
		assert _nav(dcb.info_markup("h_local:abc12", False, False, None)) == ["infoBack", "cerrar"]
		_press_as_admin("infoBack", 720)
		assert sent == [("Info", None)], sent
		# From /start the list keeps the way back there, which the /info gave up.
		dcb.set_start_origin(admin, 721, "containers")
		_press_as_admin("infoBack", 721)
		assert sent[-1] == ("Info", "containers"), sent
	finally:
		dcb.send_picker, dcb.delete_message = original
		dcb.withdraw_start_menu()


def test_with_several_hosts_prune_and_ports_go_back_to_the_choice_of_host():
	"""With one host there was no choice, and nothing to go back to: they only close."""
	sent = []
	original = dcb.send_message
	dcb.send_message = lambda chat_id=None, message=None, reply_markup=None, **k: sent.append(reply_markup)
	try:
		_with_hosts([HOST_FIXTURE[0]], unreachable=())
		assert _nav(dcb.prune_types_keyboard("h_local")) == ["cerrar"]
		dcb.show_container_ports("h_local")
		assert _nav(sent[-1]) == ["cerrar"]
		_restore_hosts()

		_with_hosts(HOST_FIXTURE, unreachable=())
		assert _nav(dcb.prune_types_keyboard("h_nas")) == ["pruneHosts", "cerrar"]
		dcb.show_container_ports("h_nas")
		assert _nav(sent[-1]) == ["portsHosts", "cerrar"]
		# The choice of host is the first screen of each: only out.
		assert _nav(dcb.prune_hosts_keyboard()) == ["cerrar"]
		_press_as_admin("portsHosts", 730)
		assert f"portsHost|{HOST_FIXTURE[0]['id']}" in harness.keyboard_callbacks(sent[-1])
		assert _nav(sent[-1]) == ["cerrar"]
	finally:
		dcb.send_message = original
		_restore_hosts()


def test_back_from_a_task_of_schedule_goes_one_screen_at_a_time():
	"""
	Opened from /start, a task and the list it is picked from only closed, so
	both were given the Back of /start: from a task, two screens too far.
	Each goes back one screen, and only the menu of /schedule goes to /start.
	"""
	import schedules
	calls, add_message = _queue_recorder()
	original = dcb.message_queue.add_message
	dcb.message_queue.add_message = add_message
	admin = int(str(dcb.TELEGRAM_ADMIN).split(",")[0])
	task = dcb.schedule_manager.add({"name": "volver", "cron": "@daily", "action": "mute", "minutes": 5})

	def nav_after(press, message_id):
		del calls[:]
		dcb.set_start_origin(admin, message_id, "automation")
		_press_as_admin(press, message_id)
		assert dcb.pending_start_origin() is None
		(name, args), = calls
		assert name == "_edit_message_text_direct" and args[1] == message_id, calls
		return _nav(args[4])

	try:
		assert nav_after(f"schedOpen|{task['id']}", 711) == ["schedMenu", "cerrar"]
		assert nav_after(f"schedDelete|{task['id']}", 712) == ["schedMenu", "cerrar"]
		# The list there used to be between the two, still in a chat.
		assert nav_after("schedPick|edit", 713) == ["startCategory|automation", "cerrar"]
		assert nav_after("schedMenu", 714) == ["startCategory|automation", "cerrar"]
	finally:
		dcb.message_queue.add_message = original
		dcb.schedule_manager.delete(task["id"])


def test_the_way_back_is_added_once_and_beside_close():
	markup = dcb.create_simple_keyboard("button_close")
	once = dcb.add_start_back(markup, "containers")
	assert harness.keyboard_callbacks(once) == ["startCategory|containers", "cerrar"]
	assert harness.keyboard_callbacks(dcb.add_start_back(once, "containers")) == ["startCategory|containers", "cerrar"]
	# The builder's own keyboard is left alone: it is not always built anew.
	assert harness.keyboard_callbacks(markup) == ["cerrar"]
	# Close sharing its row moves down with Back; nothing else changes place.
	shared = dcb.build_generic_keyboard([["h:abc12", "nginx"]], set(), None, "Update")
	moved = dcb.add_start_back(shared, dcb.START_ORIGIN_ROOT)
	assert _nav(moved) == ["startMenu", "cerrar"]
	assert [c for c in harness.keyboard_callbacks(moved) if c not in ("startMenu", "cerrar")] == \
		[c for c in harness.keyboard_callbacks(shared) if c != "cerrar"]
	# A keyboard that closes nothing is not a menu.
	question = dcb.InlineKeyboardMarkup()
	question.add(dcb.InlineKeyboardButton("x", callback_data="cancelTextInput"))
	assert dcb.add_start_back(question, "containers") is question


def test_a_multi_selection_menu_from_start_with_nothing_left_goes_back():
	"""
	The last container of a /run opened from /start, with multi-selection on:
	the menu closed itself, which from there is the whole of /start gone.
	"""
	calls, add_message = _queue_recorder()
	original = dcb.message_queue.add_message
	dcb.message_queue.add_message = add_message
	try:
		dcb.set_start_origin(1, 710, "containers")
		dcb.save_multi_action(1, 710, "Run")
		dcb.close_multi_action_menu(1, 710)
		kinds = [name for name, _ in calls]
		assert kinds == ["_edit_message_text_direct"], kinds
		assert _unfolded(calls[0][1][2]) == [dcb.get_text("start_cat_containers")], calls[0][1][2]
		assert dcb.load_multi_action(1, 710) is None and dcb.start_origin(1, 710) is None

		# Typed by hand there is nothing to go back to, and it closes as before.
		calls.clear()
		dcb.save_multi_action(1, 711, "Run")
		dcb.close_multi_action_menu(1, 711)
		assert [name for name, _ in calls] == ["_delete_message_direct"], calls
		assert dcb.load_multi_action(1, 711) is None
	finally:
		dcb.message_queue.add_message = original


def test_what_an_action_answers_gets_no_way_back():
	"""
	With the menu gone, only a menu inherits its way back. What a prune freed
	closes and nothing else: a Back there painted /start over the record.
	"""
	calls, add_message = _queue_recorder()
	original = dcb.message_queue.add_message
	dcb.message_queue.add_message = add_message
	try:
		dcb.set_reply_context(1)
		dcb.hand_over_start_menu(1, "system")
		dcb.send_message(message="liberado", reply_markup=dcb.create_simple_keyboard("button_close"))
		assert _nav(calls[-1][1][2]) == ["cerrar"], _nav(calls[-1][1][2])
		# Still there for the menu that may follow it.
		assert dcb.pending_start_origin() == "system"
		sent = dcb.send_message(message="tipos", reply_markup=dcb.prune_types_keyboard("h_local"))
		assert _nav(calls[-1][1][2]) == ["startCategory|system", "cerrar"], _nav(calls[-1][1][2])
		assert dcb.start_origin(1, sent.message_id) == "system"
		# And deleting a message forgets where it was opened from.
		dcb.delete_message(sent.message_id, 1)
		assert dcb.start_origin(1, sent.message_id) is None
	finally:
		dcb.clear_reply_context()
		dcb.message_queue.add_message = original


def test_a_schedule_question_remembers_where_it_was_opened_from():
	"""
	Adding or editing a task is several messages; the menu sent when it ends
	had lost the way back the one it started from had.
	"""
	import schedules
	calls, add_message = _queue_recorder()
	original = dcb.message_queue.add_message
	dcb.message_queue.add_message = add_message
	try:
		dcb.set_reply_context(1)
		# One left open by something else must not lend its origin to this one.
		schedules.save_state(77, {"task_id": None, "task": {}, "asking": "name", "origin": "about"})
		dcb.hand_over_start_menu(1, "automation")
		schedules.start(77, {"task_id": None, "task": {}, "asking": None})
		state = schedules.load_state(77)
		assert state and state["origin"] == "automation", state
		assert dcb.pending_start_origin() is None
		calls.clear()
		schedules.close(77, state)
		schedules.send_menu()
		edits = [args for name, args in calls if name == "_edit_message_text_direct"]
		assert edits[-1][1] == state["prompt"], calls
		assert _nav(edits[-1][4]) == ["startCategory|automation", "cerrar"], _nav(edits[-1][4])
	finally:
		schedules.forget_state(77)
		dcb.clear_reply_context()
		dcb.message_queue.add_message = original


def test_an_updater_that_gave_up_is_told_and_does_not_block_the_next():
	"""It failed before touching the bot, over an image it could not pull: nothing was said, and its name was taken until a restart."""
	import docker
	updater = MagicMock(status="exited")
	client = MagicMock()
	client.containers.get.return_value = updater
	assert dcb.self_update_running(client) is False and updater.remove.called
	updater.status = "running"
	assert dcb.self_update_running(client) is True
	client.containers.get.side_effect = docker.errors.NotFound("no")
	assert dcb.self_update_running(client) is False

	finished = []
	original = dcb.delete_updater, dcb.UPDATER_LOOK_EVERY
	dcb.delete_updater, dcb.UPDATER_LOOK_EVERY = (lambda: finished.append(1)), 0
	states = iter(["running", RuntimeError("busy"), "running", "exited"])

	def reload():
		state = next(states)
		if isinstance(state, Exception):
			raise state
		updater.status = state
	updater.reload = reload
	try:
		dcb.wait_for_updater(updater)
		assert finished == [1], finished
	finally:
		dcb.delete_updater, dcb.UPDATER_LOOK_EVERY = original


def test_an_automatic_update_that_fails_is_left_to_be_done_by_hand():
	"""It was in no list, though every pass tried it again. And one that was only created is as stopped as one that ended."""
	_with_hosts([HOST_FIXTURE[0]], unreachable=())
	web, new = _container("web", "running", image="nginx:1"), _container("nuevo", "created", image="nginx:1")
	for fake in (web, new):
		fake.listed = False
	checked = []
	original = dcb.registry_update
	dcb.registry_update = lambda client, host_id, container, image, pulled: checked.append(container.name) or (True, ("1", "2"))
	store.set_container_update_mode("h_local", "web", "auto")
	was = store.get("bot.check_update_stopped_containers")
	store.set("bot.check_update_stopped_containers", False)
	try:
		monitor = dcb.DockerUpdateMonitor()
		found, new_ones = monitor._check_host({"id": "h_local"}, dcb.manager("h_local"), False, [web, new])
		assert checked == ["web"] and found == [] and not new_ones, (checked, found)
		assert [target[2] for target in monitor._auto_targets] == ["web"]
		assert dcb.read_container_update_status("nginx:1", "web", "h_local") is True
	finally:
		dcb.registry_update = original
		store.set("bot.check_update_stopped_containers", was)
		store.forget_host_containers("h_local")
		dcb.save_container_update_status("nginx:1", "web", None, "h_local")
		_restore_hosts()

