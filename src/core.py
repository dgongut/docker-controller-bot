import collections
import contextlib
import contextvars
import docker
import functools
import hashlib
import html
import ipaddress
import io
import itertools
import json
import math
import os
import re
import requests
import shlex
import signal
import sys
import telebot
import threading
import time
import uuid
import migration
import buttons
import store
import telemetry
import unraid
from config import *
from croniter import croniter
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any, Optional
from urllib.parse import urlsplit
from telebot.types import InlineKeyboardButton
from telebot.types import InlineKeyboardMarkup
from compose_generator import DEFAULT_CPU_PERIOD, ComposeGenerator
from formatting import (
	EVENT_LOG_LINES, bullets, by_host, render_container_info, comparison_body, container_line, day_and_time, describe_exit_code, folded, footer, human_bytes, human_duration, log_excerpt, plain_log, release_notes_url, table, telegram_head, telegram_tail, time_ago, title,
)
from docker_update import container_platform, extract_container_config, image_repository, image_version, name_shared_namespaces, perform_update, pull_checked, remove_container, stop_container, stop_grace, updates_in_progress
from docker_compose_manager import (
    ComposeDetector,
    ComposeProjectInfo,
    ComposeProjectManager
)
from schedule_manager import ScheduleManager, is_valid_cron
from own_container import candidates as own_container_ids
from port_manager import PortManager, published_ports
import callback_registry
import container_listing
import host_registry
from i18n import get_text, language
from logger import debug, error, forget_failures, recent_failures, warning
from message_queue import MessageQueue

VERSION = "5.9.1"

_unmute_timer = None
_mute_lock = threading.Lock()  # Lock for thread-safe mute timer operations
_cache_lock = threading.Lock()  # Lock for thread-safe cache operations
_menu_refresh_lock = threading.Lock()  # Serialises multi-action menu repaints

# How often the background daemons look at their settings again. Long waits are
# slept in steps of this size so a change made from /settings is picked up
# during the wait instead of after it.
UPDATE_CHECK_POLL_SECONDS = 60

def sizeof_fmt(num, suffix="B"):
	for unit in ("", "Ki", "Mi", "Gi", "Ti", "Pi", "Ei", "Zi"):
		if abs(num) < 1024.0:
			return f"{num:3.1f} {unit}{suffix}"
		num /= 1024.0
	return f"{num:.1f} Yi{suffix}"


# Initial variable validation
if TELEGRAM_TOKEN is None or TELEGRAM_TOKEN == '':
	error("You need to configure the bot token with the TELEGRAM_TOKEN variable")
	sys.exit(1)
# The administrators' ids, read once. Spaces around the commas, or one after
# the last, are how a list is commonly written: compared as typed, "123, 456"
# left the second administrator out with no hint of why.
ADMIN_IDS = frozenset(a.strip() for a in str(TELEGRAM_ADMIN or "").split(",") if a.strip())
if not ADMIN_IDS:
	error("You need to configure the chatId of the user who will interact with the bot with the TELEGRAM_ADMIN variable")
	sys.exit(1)
if str(ANONYMOUS_USER_ID) in ADMIN_IDS:
	error("You cannot be anonymous to control the bot. In the variable TELEGRAM_ADMIN you have to put your user id.")
	sys.exit(1)
if TELEGRAM_GROUP is None or TELEGRAM_GROUP.strip() == '':
	if len(ADMIN_IDS) > 1:
		error("Multiple administrators can only be specified if used in a group (using the TELEGRAM_GROUP variable)")
		sys.exit(1)
	TELEGRAM_GROUP = next(iter(ADMIN_IDS))
else:
	TELEGRAM_GROUP = TELEGRAM_GROUP.strip()

try:
	TELEGRAM_THREAD = int(TELEGRAM_THREAD)
except:
	error(f"The variable TELEGRAM_THREAD is the thread within a supergroup, it is a numeric value. It has been set to {TELEGRAM_THREAD}.")
	sys.exit(1)

# Resolve storage and run the one-time migrations before anything reads a
# setting. On the first start after updating from 4.x this seeds the settings
# file from the environment, so every value the user had in their compose is
# the value they keep.
_migration = migration.run()
LOCAL_HOST_ID = _migration.host_id

def button_columns():
	"""
	How many buttons per row the container lists use.

	Clamped to what Telegram accepts, so a hand-edited settings file cannot
	produce a keyboard the API rejects.
	"""
	try:
		columns = int(store.get("bot.button_columns"))
	except (TypeError, ValueError):
		columns = 2
	return max(1, min(columns, 8))

def notification_channel():
	"""Chat id container status notifications go to, or None when unset."""
	configured = str(store.get("bot.notification_channel") or "").strip()
	return configured or None

# Instantiate the bot
bot = telebot.TeleBot(TELEGRAM_TOKEN, num_threads=8)

# Instantiate the ScheduleManager
schedule_manager = ScheduleManager(store.root(), store.SCHEDULES_FILE)

# Instantiate the global message queue
message_queue = MessageQueue(delay_between_messages=0.1, max_retries=5)

# ============================================================================
# REPLY CONTEXT
# ============================================================================
# The bot answers wherever the interaction happened: a private chat with the bot
# or TELEGRAM_GROUP (optionally a specific topic of it). Every handler stores
# that origin here so the send helpers can default to it instead of always
# writing to TELEGRAM_GROUP. Background daemons (docker events, update checks,
# schedules) run without a context and fall back to TELEGRAM_GROUP, while status
# change notifications keep going to the configured notification channel.
_reply_context = threading.local()

def set_reply_context(chat_id, message_thread_id=None):
	"""Records the chat/topic the update being handled comes from"""
	_reply_context.chat_id = chat_id
	_reply_context.thread_id = message_thread_id

def clear_reply_context():
	"""Clears the context so a reused worker thread does not inherit it"""
	_reply_context.chat_id = None
	_reply_context.thread_id = None
	_reply_context.start_menu = None
	_reply_context.vacant = None
	_reply_context.pressed = None
	_reply_context.press = None
	_reply_context.pressed_screen = None
	_reply_context.not_found = None

def reply_target():
	"""Where the update being handled came from, as (chat, topic), or None outside of a handler: for whoever answers it from another thread."""
	chat_id = getattr(_reply_context, "chat_id", None)
	return (chat_id, getattr(_reply_context, "thread_id", None)) if chat_id is not None else None

def get_reply_chat_id():
	"""Chat the bot must answer in, or TELEGRAM_GROUP outside of a handler"""
	chat_id = getattr(_reply_context, "chat_id", None)
	if chat_id is None:
		return TELEGRAM_GROUP
	return chat_id

def get_reply_thread_id(chat_id):
	"""
	Topic to post into for a given chat, or None when it has none.

	The chat currently being answered uses the topic of the incoming message,
	TELEGRAM_GROUP falls back to TELEGRAM_THREAD (notifications coming from
	background daemons, or a topic that could not be detected) and any other chat
	(a private chat, the notification channel) has no topics at all.
	"""
	context_chat_id = getattr(_reply_context, "chat_id", None)
	thread_id = None
	if context_chat_id is not None and str(chat_id) == str(context_chat_id):
		thread_id = getattr(_reply_context, "thread_id", None)
	if not thread_id and str(chat_id) == str(TELEGRAM_GROUP):
		thread_id = TELEGRAM_THREAD
	if not thread_id or int(thread_id) == 1:
		return None
	return int(thread_id)

def is_allowed_origin(chat, user_id):
	"""
	Whether the bot accepts commands coming from a given chat.

	Being an administrator is not enough on its own: the bot answers wherever it
	is talked to, so it only listens to the private chat of the administrator
	itself and to TELEGRAM_GROUP. Any other group the bot may have been added to
	is ignored, otherwise its members would get to read the answers.
	"""
	if chat.type == "private":
		return str(chat.id) == str(user_id)
	return str(chat.id) == str(TELEGRAM_GROUP)

def topic_of(message):
	"""
	The forum topic a message was written in, 1 for the general one.

	Only forums have topics. Elsewhere Telegram still fills message_thread_id
	in a reply —with the message the thread of replies started from— and
	taking that for a topic ignored, without a word, a command written as a
	reply to someone else.
	"""
	if not getattr(message.chat, "is_forum", False):
		return 1
	return message.message_thread_id or 1


# How long a question the bot asked can be answered by writing: /exec's
# command, a setting, a port, a step of /schedule. The answer carries only who
# wrote it, so the question also remembers the chat it was asked in. Without
# either, any loose message from the admin, days later and in another chat,
# was taken as the answer: posted to the group as a command to confirm, or
# saved as a host's alias.
PENDING_ANSWER_SECONDS = 15 * 60

def asked_here(value):
	"""A pending question's state, stamped with where and when it was asked."""
	value = dict(value)
	value["asked_in"] = str(get_reply_chat_id())
	value["asked_at"] = time.time()
	return value

def answerable(state, chat_id):
	"""The pending state if a message in `chat_id` now can answer it, else None."""
	if not isinstance(state, dict):
		return None
	asked_at = state.get("asked_at")
	if not isinstance(asked_at, (int, float)) or time.time() - asked_at > PENDING_ANSWER_SECONDS:
		return None
	if str(state.get("asked_in")) != str(chat_id):
		return None
	return state

def last_asked(*states):
	"""The same states, with only the one asked last: the others become None."""
	last = max((state for state in states if state), key=lambda state: state["asked_at"], default=None)
	return [state if state is last else None for state in states]

def with_reply_context(handler):
	"""Binds the reply context for the whole lifetime of a Telegram handler"""
	@functools.wraps(handler)
	def wrapper(update):
		origin = update.message if isinstance(update, telebot.types.CallbackQuery) else update
		if origin is not None and getattr(origin, "chat", None) is not None:
			# Only forums have real topics; in any other chat message_thread_id
			# may just point at the message being replied to
			is_forum = bool(getattr(origin.chat, "is_forum", False))
			set_reply_context(origin.chat.id, origin.message_thread_id if is_forum else None)
		else:
			clear_reply_context()
		forget_failures()
		try:
			return handler(update)
		finally:
			drop_vacant_message()
			clear_reply_context()
	return wrapper

# ----------------------------------------------------------------------------
# What makes a sound
# ----------------------------------------------------------------------------
#
# Answering whoever has just asked makes none: they are looking. Neither does a
# container that starts, or stops because it was told to. What fails does, and
# so does any other news nobody was waiting for. An edit cannot: Telegram has no
# way to ask for it, so what fails is sent, see replace_message.

@contextlib.contextmanager
def sounding(sound):
	"""What is sent inside makes a sound, or does not, whoever it is for."""
	previous = getattr(_reply_context, "sound", None)
	_reply_context.sound = sound
	try:
		yield
	finally:
		_reply_context.sound = previous

def sends_silently():
	"""Whether a message sent now arrives without a sound."""
	sound = getattr(_reply_context, "sound", None)
	if sound is None:
		return getattr(_reply_context, "chat_id", None) is not None
	return not sound

# ----------------------------------------------------------------------------
# The message being left
# ----------------------------------------------------------------------------
#
# Pressing a button leaves its message behind for another. Deleting it and
# sending the next one made the chat jump, so it is left vacant instead: the
# first message sent to that chat while the same press is handled is painted
# on it, and it is only deleted if nothing was.
#
# Unless something else has been opened on it since, as moved_on says. Then
# what comes is sent, and the message is left alone.
#
# Not when a question is answered by typing. Whoever writes is at the end of
# the chat, and with notifications arriving meanwhile the question can be far
# above: it is deleted, and what follows is sent.

def leave_message(message_id, chat_id=None):
	"""Leaves a message for the next one to be painted on, instead of deleting it."""
	if chat_id is None:
		chat_id = get_reply_chat_id()
	if not message_id or moved_on(chat_id, message_id):
		return
	if getattr(_reply_context, "chat_id", None) is None:
		# Outside of a handler nobody would delete it if nothing took its place.
		delete_message(message_id, chat_id)
		return
	vacant = getattr(_reply_context, "vacant", None)
	if vacant and vacant != (chat_id, message_id):
		delete_message(vacant[1], vacant[0])
	_reply_context.vacant = (chat_id, message_id)

def leave_screen(chat_id, message_id):
	"""Leaves a screen a button was pressed on for whatever that opens, painted on it."""
	if moved_on(chat_id, message_id):
		return
	# Opened from /start: what replaces it still goes back there. One in
	# several pieces has it noted on the last.
	origin = next(filter(None, (start_origin(chat_id, piece) for piece in (message_id, *companions(chat_id, message_id)))), None)
	if origin:
		clear_start_origin(chat_id, message_id)
		hand_over_start_menu(chat_id, origin)
	leave_message(message_id, chat_id)
	if delete_companions(chat_id, message_id):
		# Only the piece pressed is known: nothing to go back to.
		forget_pressed_message()

def take_vacant_message(chat_id=None):
	"""The message left vacant in `chat_id` —any, without it— as (chat, message), no longer vacant; or None."""
	vacant = getattr(_reply_context, "vacant", None)
	if not vacant or (chat_id is not None and str(vacant[0]) != str(chat_id)):
		return None
	_reply_context.vacant = None
	if moved_on(*vacant):
		return None
	_paints_its_own(*vacant)
	return vacant

def drop_vacant_message():
	"""Deletes the message left vacant when nothing was painted on it."""
	vacant = take_vacant_message()
	if vacant:
		delete_message(vacant[1], vacant[0])

# What a question's Back sends: the screen that was on its message before it.
PREVIOUS_SCREEN = "previousScreen"

def _previous_screen_key(chat_id, message_id):
	return f"previous_{chat_id}_{message_id}"

def note_pressed_message(message, data=None):
	"""Keeps what the pressed message shows, for the Back of a question painted on it. `data` is the button pressed."""
	try:
		text = buttons.opened_at(buttons.message_html(message), data)
		markup = buttons.message_markup(message)
		# What a button copies too: it has nothing to tell the bot.
		rows = [[[button.text, button.callback_data, button.style, button.copy_text.text if button.copy_text else None]
				for button in row] for row in (markup.keyboard if markup else ())]
	except (AttributeError, TypeError):
		text = rows = None
	_reply_context.pressed = {"chat": message.chat.id, "message": message.message_id,
							"text": text, "rows": rows, "rich": buttons.is_rich(message),
							"info": read_cache_item(_info_key(message.chat.id, message.message_id))} if text and rows is not None else None

# The last presses that left their message, and when, to know a repeated one.
_left_messages = {}
_left_lock = threading.Lock()
# How long the same button of the same screen is taken for the same press. Not
# for good: what an action paints can be what was there, as a task run twice.
REPEATED_PRESS_SECONDS = 5

def _screen_pressed(call, each_user):
	"""
	What tells a press from the next. The text and the buttons too: a message
	painted twice in a second has the same date both times.
	"""
	message, pressed = call.message, getattr(_reply_context, "pressed", None) or {}
	return (message.chat.id, message.message_id, message.edit_date or message.date, call.data,
			call.from_user.id if each_user else None, pressed.get("text"), str(pressed.get("rows")))

def pressed_already(call, each_user=False):
	"""
	Whether a press is on a screen its message no longer shows: the button is
	not on it any more, or this same screen has just been left with it. With
	`each_user`, by this same user: a question waits for whoever it asks.
	"""
	message = call.message
	known = buttons.message_callbacks(message)
	if known is None and isinstance(message, telebot.types.Message):
		return True
	if known is not None and call.data not in known:
		return True
	screen = _screen_pressed(call, each_user)
	now = time.monotonic()
	with _left_lock:
		for left, at in list(_left_messages.items()):
			if now - at > REPEATED_PRESS_SECONDS:
				del _left_messages[left]
		if screen in _left_messages:
			return True
		_left_messages[screen] = now
	return False

def allow_again(call):
	"""For a press that came to nothing and whose message is kept to try again: the next is not a repeated one."""
	with _left_lock:
		for each_user in (False, True):
			_left_messages.pop(_screen_pressed(call, each_user), None)

# What deletes something for good: its question is painted where the list was,
# so a slow double tap on a name fell on the button that confirms. And what runs
# a task, painted again in its place once it has run: the second tap ran it twice.
# Nor the yes to updating, which falls where the button that asked it was.
UNHURRIED_PRESSES = ("schedRun|", "schedMenuRun|", "updateAsked|", "updateSelected|", "update|", "delete|", "deleteWholeProject|", "prune|prune", "schedDeleteYes|", "settingsHostRemoveConfirm|")
# Less than it takes to read the question.
READING_SECONDS = 1
# When each message was last painted, for a moment.
_painted_at = {}

def note_painted(chat_id, message_id):
	now = time.monotonic()
	with _left_lock:
		for painted, at in list(_painted_at.items()):
			if now - at > READING_SECONDS:
				del _painted_at[painted]
		_painted_at[(str(chat_id), message_id)] = now

def pressed_too_soon(call):
	"""Whether a press that deletes comes before anyone could have read what it confirms."""
	if not str(call.data).startswith(UNHURRIED_PRESSES):
		return False
	with _left_lock:
		at = _painted_at.get((str(call.message.chat.id), call.message.message_id))
	return at is not None and time.monotonic() - at < READING_SECONDS

# The last message sent to each chat, to know whether another one is the last.
_last_sent = {}

def note_sent(chat_id, sent):
	message_id = getattr(sent, "message_id", None)
	if isinstance(message_id, int):
		_last_sent[str(chat_id)] = message_id

def last_sent(chat_id):
	return _last_sent.get(str(chat_id))

def forget_pressed_message():
	"""For a press on something that cannot be shown again whole: a question asked there has no Back to it."""
	if getattr(_reply_context, "pressed", None):
		_reply_context.pressed["rows"] = None

def _pressed_message(chat_id, message_id):
	"""What note_pressed_message kept, if that is the message being pressed."""
	pressed = getattr(_reply_context, "pressed", None)
	return pressed if pressed and pressed["message"] == message_id and str(pressed["chat"]) == str(chat_id) else None

# What the last messages say, for the ones Telegram no longer lets be deleted:
# past 48 hours it refuses, and Close did nothing. They lose their buttons
# instead, which are part of the message, so it takes painting it again.
_shown = collections.OrderedDict()
SHOWN_KEPT = 200

def note_shown(chat_id, message_id, text):
	"""`text` is None for a message that has become a file: what it said is gone."""
	with _left_lock:
		_shown.pop((str(chat_id), message_id), None)
		if text is None:
			return
		_shown[(str(chat_id), message_id)] = text
		while len(_shown) > SHOWN_KEPT:
			_shown.popitem(last=False)

def shown_text(chat_id, message_id):
	with _left_lock:
		return _shown.get((str(chat_id), message_id))

# Which screen each message shows: a number that changes every time another one
# is opened on it, and the press that did, as (its number, its button). Not when
# the same is painted again: a log being followed or a list that shows what was
# done from it are still what was pressed.
_screens = collections.OrderedDict()
SCREENS_KEPT = 1000
_screen_numbers = itertools.count(1)

def note_screen(chat_id, message_id, press=None):
	"""Another screen on a message, opened by `press`; or none any more, having been closed."""
	with _left_lock:
		_screens.pop((str(chat_id), message_id), None)
		number = next(_screen_numbers)
		_screens[(str(chat_id), message_id)] = number, press or (number, None)
		while len(_screens) > SCREENS_KEPT:
			_screens.popitem(last=False)

def screen_of(chat_id, message_id):
	"""The screen on a message, as (its number, the press that opened it)."""
	with _left_lock:
		return _screens.get((str(chat_id), message_id), (0, (0, None)))

def note_press(chat_id, message_id, data):
	"""
	Keeps which button is being attended, when it was pressed and on what
	screen. Again for one that had to wait its turn, and is for whatever is
	there by then.
	"""
	_reply_context.press = next(_screen_numbers), data
	_reply_context.pressed_screen = screen_of(chat_id, message_id)[0]

def pressed_by():
	"""The press being attended, for note_screen, or None outside of one."""
	return getattr(_reply_context, "press", None)

def _another_screen(chat_id, message_id, pressed, press):
	"""
	Whether a message shows another screen than the one numbered `pressed`.
	What the same button opened is not: pressed again because it was taking
	long, it is painted over itself, and not left there twice.
	"""
	number, (_when, data) = screen_of(chat_id, message_id)
	return number != pressed and not (press and data is not None and data == press[1])

def moved_on(chat_id, message_id):
	"""
	Whether the message whose button is being attended shows another screen by
	now, or has been closed. Asked before painting on it what a slow host has
	answered: it covered whatever had been opened meanwhile, a question waiting
	to be typed an answer included. Not once what was pressed has been painted:
	from there on the message is its own.
	"""
	pressed = getattr(_reply_context, "pressed_screen", None)
	return pressed is not None and _pressed_message(chat_id, message_id) is not None and _another_screen(chat_id, message_id, pressed, pressed_by())

def superseded(chat_id, message_id):
	"""
	Whether something pressed later on the same message is already on it, for
	what goes from a screen to another in its place: the last one pressed is
	the one that stays, whichever ends first.
	"""
	press = pressed_by()
	return press is not None and _pressed_message(chat_id, message_id) is not None and screen_of(chat_id, message_id)[1][0] > press[0]

def _paints_its_own(chat_id, message_id):
	"""Notes that what was pressed is painted on its message from here on; see moved_on."""
	if _pressed_message(chat_id, message_id):
		_reply_context.pressed_screen = None

def keep_pressed_screen(chat_id, message_id):
	"""Keeps what the message being pressed shows, to paint it again. False when it has no buttons to go back to."""
	pressed = _pressed_message(chat_id, message_id)
	if not pressed or not pressed["rows"]:
		return False
	write_cache_item(_previous_screen_key(chat_id, message_id), {part: pressed[part] for part in ("text", "rows", "info")})
	return True

def _with_way_back(chat_id, message_id, markup, elsewhere=False):
	"""
	A question's keyboard for the message it goes on. Its Back leads to the
	screen that was there before, kept now. With none there is no Back, and
	closing is what cancels, unless there is another way back —`elsewhere`,
	to /start—, which is added later.
	"""
	rows = getattr(markup, "keyboard", None)
	if not isinstance(rows, list) or not any(button.callback_data == PREVIOUS_SCREEN for row in rows for button in row):
		return markup
	if message_id:
		if keep_pressed_screen(chat_id, message_id):
			return markup
		if read_cache_item(_previous_screen_key(chat_id, message_id)):
			return markup
	rows = [[InlineKeyboardButton(get_text("button_cancel"), callback_data="cerrar")
			if button.callback_data == "cerrar" and not elsewhere else button
			for button in row if button.callback_data != PREVIOUS_SCREEN] for row in rows]
	return InlineKeyboardMarkup(keyboard=[row for row in rows if row], row_width=markup.row_width)

def note_previous_selection(chat_id, message_id, selected, at_once):
	"""
	What an update list had ticked, and whether in one tap, before "update all"
	ticked everything. Back to it showed nothing ticked with all of it still
	counted, so ticking one container took that one out and left the rest in.
	"""
	previous = read_cache_item(_previous_screen_key(chat_id, message_id))
	if previous:
		write_cache_item(_previous_screen_key(chat_id, message_id), dict(previous, selected=sorted(selected), at_once=at_once))

def render_previous_screen(chat_id, message_id):
	"""Back from a question to the screen it was asked on. False when it is not known any more."""
	previous = read_cache_item(_previous_screen_key(chat_id, message_id))
	if not previous:
		return False
	delete_cache_item(_previous_screen_key(chat_id, message_id))
	if "selected" in previous:
		with update_data_lock:
			containers, _selected = load_update_data(chat_id, message_id)
			if containers:
				save_update_data(chat_id, message_id, containers, set(previous["selected"]),
								load_update_page(chat_id, message_id), at_once=previous.get("at_once"))
	if "toggleUpdate|" in f'{previous["text"]}{previous["rows"]}' and repaint_update_list_whole(chat_id, message_id):
		# As it is now, and not as it was pressed: another may have ticked some.
		note_screen(chat_id, message_id, pressed_by())
		return True
	if previous.get("info"):
		write_cache_item(_info_key(chat_id, message_id), previous["info"])
	markup = InlineKeyboardMarkup(keyboard=[
		[InlineKeyboardButton(text, callback_data=data, style=style) if data
			else buttons.copy_button(text, *copied) or buttons.disabled_button(text) for text, data, style, *copied in row]
		for row in previous["rows"]])
	edit_message_text(previous["text"], chat_id, message_id, reply_markup=markup, opens=True)
	return True


def _pruned_anything(pruned):
	"""
	Whether a prune removed something: any of what Docker lists as deleted,
	or bytes freed.

	Not the bytes alone: networks free none, and a stopped container that
	never wrote anything is removed without freeing any either.
	"""
	pruned = pruned or {}
	if pruned.get('SpaceReclaimed'):
		return True
	return any(value for key, value in pruned.items() if key.endswith('Deleted'))


def through(client, container):
	"""
	`container` read again through `client`, so that what is done to it —its
	stop, its start, its removal— goes through that client too: a container
	object always uses the one it was read with. As it was if that fails.
	"""
	if client is getattr(container, "client", None):
		return container
	try:
		return client.containers.get(container.id)
	except Exception as e:
		debug(f"Could not read {getattr(container, 'name', container)} through the update client: {e}")
		return container


@dataclass
class Unused:
	"""What a prune would delete: the names worth showing, in HTML, how many there are, and at most how much they take."""
	names: list
	count: int
	size: Optional[int] = None


class DockerManager:
	"""
	Every Docker operation, against one host.

	One instance per host. The client is resolved through the registry rather
	than from the environment, so which machine an operation lands on is a
	property of the manager and never something a caller has to remember to
	pass along.
	"""

	def __init__(self, host_id=None, client=None):
		self.host_id = host_id or host_registry.local_host_id()
		self.client = client or host_registry.client(self.host_id)
		self.compose_manager = ComposeProjectManager(self.client, where=self.alias)

	@property
	def alias(self):
		"""The host's display name, for messages that have to say where."""
		return host_registry.alias(self.host_id)

	def list_containers(self, comando="", inspect=False):
		"""
		This host's containers: the bot first, then by state, then by name.

		Built from the daemon's list in one request —see container_listing—
		because what the menus, /list and the caches read is in the list
		itself. The SDK's list() is that request plus an inspect per
		container, and over ssh:// each of those is a round-trip to another
		machine. `inspect` asks for the full objects anyway, for the callers
		that read what only an inspect carries: /ports and its PortBindings.
		"""
		comando = comando.split('@', 1)[0]
		if comando == "/run":
			query = {"filters": {'status': ['paused', 'exited', 'created', 'dead']}}
		elif comando == "/stop" or comando == "/restart":
			query = {"filters": {'status': ['running', 'restarting']}}
		elif comando == "/exec":
			query = {"filters": {'status': ['running']}}
		else:
			query = {"all": True}
		if inspect:
			containers = self.client.containers.list(**query)
		else:
			containers = container_listing.list_containers(self.client, where=self.alias, **query)
		status_order = {'running': 0, 'restarting': 1, 'paused': 2, 'exited': 3, 'created': 4, 'dead': 5}
		sorted_containers = sorted(containers, key=lambda x: (
			0 if is_own_container(self.host_id, x.id, x.name) else 1,
			status_order.get(x.status, 6), x.name.lower()))
		return sorted_containers

	def container_named(self, name):
		"""
		The container with exactly this name on this host, or None.

		The daemon does the filtering rather than list_containers: this runs on
		every button press, and over ssh pulling the whole list to discard all
		but one is a round-trip the size of the machine instead of the size of
		the answer. Docker's name filter matches by substring, hence the exact
		comparison afterwards. From the list alone, without an inspect for
		each substring match: the callers want the id, and the update emoji
		the image, both of which the list says.
		"""
		for container in container_listing.list_containers(self.client, all=True, filters={"name": name}, where=self.alias):
			if container.name == name:
				return container
		return None

	# ========== COMPOSE PROJECT METHODS ==========

	def get_compose_projects(self):
		"""
		Returns all detected Docker Compose projects.

		Returns:
			dict: Dictionary {project_name: ComposeProjectInfo}
		"""
		return self.compose_manager.get_all_projects()

	def is_compose_container(self, container):
		"""
		Checks whether a container is part of a Compose project.

		Args:
			container: Docker SDK container object

		Returns:
			bool: True if it is part of a Compose project
		"""
		is_compose = ComposeDetector.is_compose_container(container)
		if is_compose:
			project_name = ComposeDetector.get_project_name(container)
			service_name = ComposeDetector.get_service_name(container)
			debug(f"Container '{container.name}' is part of compose project '{project_name}' (service: {service_name})")
		return is_compose

	def get_container_project_info(self, container):
		"""
		Returns information about the Compose project a container belongs to.

		Args:
			container: Docker SDK container object

		Returns:
			tuple: (project_name, service_name) or (None, None) if not Compose
		"""
		if not ComposeDetector.is_compose_container(container):
			return None, None

		project_name = ComposeDetector.get_project_name(container)
		service_name = ComposeDetector.get_service_name(container)
		return project_name, service_name

	def get_project_info(self, project_name):
		"""
		Returns full information about a Compose project.

		Args:
			project_name: Project name

		Returns:
			ComposeProjectInfo: Project information or None if it doesn't exist
		"""
		return self.compose_manager.get_project_info(project_name)

	# ========== END COMPOSE PROJECT METHODS ==========

	def stop_container(self, container_id, container_name, from_schedule=False):
		try:
			if is_own_container(self.host_id, container_id, container_name):
				return get_text("error_can_not_do_that")
			container = self.client.containers.get(container_id)
			ref = make_ref(self.host_id, container_id)
			if not from_schedule and container.status in ("exited", "dead", "created"):
				# Docker takes it, does nothing and tells nobody: said here, or
				# the "stopping…" just went away.
				answer_in_place(ref, container_name, "already_stopped")
				return None
			between_attempts = container.status == "restarting"
			stop_container(container)
			if between_attempts:
				# Docker sends no event of this one: it was not running.
				event_monitors.forget_loop(self.host_id, container_name)
				tell_in_place(ref, container_name, container.labels, "stopped_container", asked=not from_schedule)
				return None
			# Send confirmation only for manual commands when the event monitor
			# will not: muted, or a container whose notifications leave this out
			if from_schedule is False and (is_muted() or notification_level(self.host_id, container_name, container.labels)[0]):
				answer_in_place(ref, container_name, "stopped_container")
			return None
		except Exception as e:
			error(f"Could not stop container {container_name}. Error: [{e}]")
			return failure_text("error_stopping_container", container_name)

	def restart_container(self, container_id, container_name, from_schedule=False):
		try:
			if is_own_container(self.host_id, container_id, container_name):
				return get_text("error_can_not_do_that")
			container = self.client.containers.get(container_id)
			with told_as_one_restart(make_ref(self.host_id, container_id), container_name, container.labels, asked=not from_schedule):
				# With the time to stop it asked for: left out, the SDK says ten
				# seconds, and a database that needs a minute was killed.
				container.restart(timeout=stop_grace(container))
			return None
		except Exception as e:
			error(f"Could not restart container {container_name}. Error: [{e}]")
			return failure_text("error_restarting_container", container_name)

	def start_container(self, container_id, container_name, from_schedule=False):
		try:
			if is_own_container(self.host_id, container_id, container_name):
				return get_text("error_can_not_do_that")
			container = self.client.containers.get(container_id)
			ref = make_ref(self.host_id, container_id)
			if container.status == "paused":
				# Docker refuses to start one: what it needs is to go on.
				container.unpause()
				tell_in_place(ref, container_name, container.labels, "resumed_container", asked=not from_schedule)
				return None
			if not from_schedule and container.status == "running":
				answer_in_place(ref, container_name, "already_running")
				return None
			container.start()
			# Send confirmation only for manual commands when the event monitor
			# will not: muted, or a container whose notifications leave this out
			if from_schedule is False and (is_muted() or notification_level(self.host_id, container_name, container.labels)[0]):
				answer_in_place(ref, container_name, "started_container")
			return None
		except Exception as e:
			error(f"Could not start container {container_name}. Error: [{e}]")
			return failure_text("error_starting_container", container_name)

	def show_logs(self, container_id, container_name):
		"""The end of a container's log, as the /logs message shows it, or None when it cannot be read."""
		try:
			container = self.client.containers.get(container_id)
			# Only the end, which is all the message shows. Without a tail the
			# daemon sent the whole history, gigabytes of it under json-file,
			# which never rotates unless told to. And whatever bytes it holds: a
			# single one that was not UTF-8 failed every /logs of that container.
			logs = plain_log(container.logs(tail=LOGS_TAIL_LINES).decode("utf-8", errors="replace"))
			# Escaped because the message is parsed as HTML and this is whatever
			# the process inside the container decided to print: a single "<"
			# in its output would have Telegram reject the whole message, and
			# the user would see "the logs could not be shown" for a container
			# that is working fine.
			if not logs.strip():
				return f'{title(get_text("logs", container_name), 3)}\n{get_text("logs_empty")}'
			return get_text("showing_logs", container_name, html.escape(telegram_tail(logs, LOGS_SHOWN)))
		except Exception as e:
			error(f"The logs for container {container_name} could not be shown. Error: [{e}]")
			return None

	def show_logs_raw(self, container_id, container_name):
		"""
		The container's log as (text, cut), or None when it could not be read.

		Read as a stream keeping only the last LOGFILE_MAX_BYTES: a log of
		gigabytes read whole, two or three copies of it in memory, took the bot
		down on a small machine, and Telegram would not have taken more than
		50 MB of it anyway. None rather than an error text, which was sent as
		if it were the log.
		"""
		try:
			container = self.client.containers.get(container_id)
			stream = container.logs(stream=True, follow=False)
			kept = bytearray()
			cut = False
			for chunk in ([stream] if isinstance(stream, (bytes, bytearray)) else stream):
				kept += chunk
				if len(kept) > 2 * LOGFILE_MAX_BYTES:
					del kept[:len(kept) - LOGFILE_MAX_BYTES]
					cut = True
			if len(kept) > LOGFILE_MAX_BYTES:
				del kept[:len(kept) - LOGFILE_MAX_BYTES]
				cut = True
			text = kept.decode("utf-8", errors="replace")
			# Every byte that was not UTF-8 grows to three once written out again.
			if len(text.encode("utf-8")) > LOGFILE_MAX_BYTES:
				text = text[-(LOGFILE_MAX_BYTES // 3):]
				cut = True
			if cut:
				# From the first whole line.
				text = text.split("\n", 1)[-1]
			return text, cut
		except Exception as e:
			error(f"The logs for container {container_name} could not be shown. Error: [{e}]")
			return None

	def get_docker_compose(self, container_id, container_name):
		try:
			container = self.client.containers.get(container_id)
			return generate_docker_compose(container)
		except Exception as e:
			error(f"Could not show docker compose for container {container_name}. Error: [{e}]")
			# None, not the error text: compose() looked for an "Error" prefix
			# that no translation has, and sent the error as docker-compose.txt.
			return None

	def get_project_info_formatted(self, project_name, project_info=None):
		"""
		Returns formatted information about a Compose project for display to the user.

		Args:
			project_name: Project name
			project_info: The project, for whoever has it already

		Returns:
			str: Formatted text with the project information
		"""
		try:
			project_info = project_info or self.get_project_info(project_name)
			if not project_info:
				return get_text("error_project_not_found", html.escape(str(project_name)))

			# Basic information. Everything below comes from Compose labels on
			# the containers, so it is escaped: the message is parsed as HTML
			# and a path or a service name carrying a "<" would have Telegram
			# reject it whole.
			parts = [title(f'📦 {html.escape(project_name)}')]
			rows = []
			working_dir = project_info.get_working_dir()
			if working_dir:
				rows.append((get_text("project_working_dir"), html.escape(str(working_dir))))
			config_files = project_info.get_config_files()
			if config_files:
				# Only the file name
				rows.append((get_text("project_config_file"), html.escape(os.path.basename(config_files))))
			rows.append((get_text("project_services_count"), project_info.get_container_count()))
			parts.append(table(rows))

			# Each service with its state and image, and what it depends on
			services, dependencies = [], []
			listed = project_containers_in_order(project_info)
			# A service of several replicas is not one of them, and opens none.
			refs = {name: container_ref(self.host_id, container) for name, container in listed}
			for service_name, container in listed:
				# Shortened when it is too long
				image = container.attrs.get('Config', {}).get('Image', 'N/A')
				image = image if len(image) <= 30 else image[:27] + "..."
				services.append(f"{get_status_emoji(container.status, container.name, container, self.host_id)} "
								f"{named(refs[service_name], service_name)}<br>{html.escape(image)}")
				# Only their names: the label also carries under what condition
				depends_on = self.compose_manager.get_service_dependencies(container)
				if depends_on:
					# Once for a service, however many replicas it has.
					service = ComposeDetector.get_service_name(container) or service_name
					depends = f"{named(refs.get(service), service)} → {', '.join(named(refs.get(name), name) for name in depends_on)}"
					if depends not in dependencies:
						dependencies.append(depends)
			parts += [title(f'📋 {get_text("project_services_list")}', 3), bullets(services),
						title(f'🔗 {get_text("project_dependencies")}', 3),
						bullets(dependencies) if dependencies else get_text("project_no_dependencies")]
			text = "\n".join(parts)

			return text

		except Exception as e:
			error(f"Could not display information for project {project_name}. Error: [{e}]")
			return get_text("error_showing_info_project", html.escape(str(project_name)))

	def get_info(self, container_id, container_name):
		"""
		The /info of a container: (text, has_update, can_start, info).

		`info` is what was gathered, for the button that sets what to do with
		a new version and to draw the text again when it is pressed; None when
		it could not be gathered and there is nothing to set.

		Everything is gathered here and drawn in formatting.render_container_info,
		so what the message says and how it looks are tested apart.
		"""
		try:
			container = self.client.containers.get(container_id)
			info = gather_container_info(self, container)
			return (render_container_info(info), info.get("has_update") is True,
					START_BUTTONS.get(info["status"], info["status"] in ("exited", "dead", "created")), info)
		except Exception as e:
			error(f"Could not display information for container {container_name}. Error: [{e}]")
			return failure_text("error_showing_info_container", container_name), False, False, None

	def update_client(self):
		"""
		The client the steps of an update go through, which waits
		host_registry.UPDATE_TIMEOUT_SECONDS rather than thirty seconds.

		An update that gives up halfway is the worst way for one to fail: the
		container is stopped, and the rollback is left to a host that has just
		stopped answering in time. Measured on a disk slowed down to 50 IOPS,
		right after Docker deleted an image of a hundred thousand files: a
		container that exited at once took 128 s to show as stopped. With the
		working client the stop gave up at forty seconds, the rollback's start
		at thirty, and the container was left stopped on its old image. With
		this one the update went through.
		"""
		try:
			return host_registry.update_client(self.host_id)
		except host_registry.HostUnavailable:
			return self.client

	def update(self, container_id, container_name, message, bot, tag=None):
		"""
		Update a container with a new image while preserving all configuration.
		Uses docker_update module for the actual update logic.
		"""
		try:
			if is_own_container(self.host_id, container_id, container_name):
				# Self-update: hand the job to the updater container.
				#
				# Always on the local socket, never on self.client: the bot's
				# own container exists on exactly one host, so running the
				# updater anywhere else would look for a container that is not
				# there. Reaching this from another host's menu is possible,
				# because the bot appears in its own listing.
				local = host_registry.client(host_registry.local_host_id())
				if self_update_running(local):
					return get_text("error_update_running", container_name)
				if not tag:
					container_environment = {'CONTAINER_NAME': container_name}
				else:
					container_environment = {'CONTAINER_NAME': container_name, 'TAG': tag}
				container_volumes = {'/var/run/docker.sock': {'bind': '/var/run/docker.sock', 'mode': 'rw'}}
				# The version it is leaving, for the bot that comes back to say
				# what it updated from: it is the only one that will know.
				store.state_set("self_update_from", VERSION)
				new_container = local.containers.run(
					UPDATER_IMAGE,
					name=UPDATER_CONTAINER_NAME,
					environment=container_environment,
					volumes=container_volumes,
					network_mode="bridge",
					detach=True
				)
				threading.Thread(target=wait_for_updater, args=(new_container,), name="self-update", daemon=True).start()
				return get_text("self_update_message")
			else:
				# Regular container update. Looked up through the working
				# client first, so that a host that is gone still says so in
				# thirty seconds rather than ten minutes.
				client = self.update_client()
				container = through(client, self.client.containers.get(container_id))
				if might_be_the_bot(self.host_id, container_image(container)):
					# The last moment to notice: from here on it is stopped,
					# and the bot with it, with nobody left to start the new one.
					warning(f"Not updating {container_name}: it might be me, and I cannot tell")
					return get_text("error_update_maybe_the_bot", container_name)

				# Extract all configuration from current container
				config = extract_container_config(container, tag)

				# Perform the update using the extracted configuration
				result = perform_update(
					client=client,
					container=container,
					config=config,
					container_name=container_name,
					message=message,
					edit_message_func=edit_message_text,
					debug_func=debug,
					error_func=error,
					get_text_func=get_text,
					save_status_func=lambda image, name, has_update: save_container_update_status(image, name, has_update, self.host_id),
					container_id_length=CONTAINER_ID_LENGTH,
					telegram_group=message.chat.id if message else get_reply_chat_id(),
					# Where the progress went: an auto-update reports to the
					# notification channel, a button to the chat it was pressed in.
					notify_func=update_notify(self.host_id, message.chat.id if message else None),
					remove_image_func=lambda image_id: delete_old_image_later(self.host_id, image_id),
				)
				return with_log(result) if result == get_text("error_updating_container", container_name) else result
		except Exception as e:
			error(f"Could not update container {container_name}. Error: [{e}]")
			return failure_text("error_updating_container", container_name)

	def recreate_with_overrides(self, container_id, container_name, config_overrides):
		"""
		Recreates a container in-place using its current image, applying the
		given overrides to the extracted configuration before recreation.
		Skips the image pull (the image does not change) and the
		`save_container_update_status` write (nothing was actually updated).

		Used to rewrite HostConfig namespace fields (NetworkMode, IpcMode,
		PidMode, UTSMode) that point at a container id which has just been
		replaced (e.g. dependents of a recreated parent that share its
		network/ipc/pid/uts namespace).
		"""
		try:
			client = self.update_client()
			container = through(client, self.client.containers.get(container_id))
			config = extract_container_config(container, tag=None)
			if config_overrides:
				config.update(config_overrides)
			result = perform_update(
				client=client,
				container=container,
				config=config,
				container_name=container_name,
				message=None,
				edit_message_func=lambda *a, **kw: None,
				debug_func=debug,
				error_func=error,
				get_text_func=get_text,
				save_status_func=lambda *a, **kw: None,
				container_id_length=CONTAINER_ID_LENGTH,
				telegram_group=TELEGRAM_GROUP,
				skip_pull=True,
				notify_func=update_notify(self.host_id, None),
			)
			return result
		except Exception as e:
			error(f"Could not recreate container {container_name}. Error: [{e}]")
			# Without the log: whoever asked says it failed in their own words,
			# and shows it there.
			return get_text("error_updating_container", container_name)

	def force_check_update(self, container_id, back=None):
		"""
		/checkupdate on one container: asks the registry now and answers with
		the update and its button, or that it is up to date.

		A check that fails says the image could not be pulled, whatever it
		failed on: a pull the daemon cut halfway used to take the
		"downloading" line away and answer nothing. And it leaves what was
		known as it was, as the periodic one does: forgotten, an update already
		announced was announced again by the next check that worked.

		`back` is what goes back to the list it was picked from, whose place
		the answer takes: without it, checking the next one was typing the
		command again. Asked for by its name there is no list.
		"""
		out = lambda markup=None: _add_navigation(markup or InlineKeyboardMarkup(row_width=1), back) if back else markup
		loading_msg = None
		container = None
		image_with_tag = ''
		try:
			container = self.client.containers.get(container_id)
			image_with_tag = container.attrs.get('Config', {}).get('Image', '')

			# Show loading message while pulling the image (can be slow for big images)
			loading_msg = send_message(message=get_text("fetching_image_data"))
			try:
				has_update, versions = registry_update(self.client, self.host_id, container, image_with_tag, {})
			finally:
				if loading_msg:
					leave_message(loading_msg.message_id)
			save_container_update_status(image_with_tag, container.name, has_update, self.host_id, versions)

			if has_update:
				markup = InlineKeyboardMarkup(row_width = 1)
				markup.add(InlineKeyboardButton(get_text("button_update"), callback_data=f"confirmUpdate|{container_ref(self.host_id, container)}", style=buttons.BLUE))
				sent_message = send_message(
					message=f'{get_text("available_update")}\n{by_host([(self.host_id, container_line(container.name, *versions, opens=f"confirmUpdate|{container_ref(self.host_id, container)}"))])}',
					reply_markup=out(markup))
				# Save container cache for this notification
				if sent_message:
					save_container_cache(sent_message.chat.id, sent_message.message_id, [container], self.host_id)
			else:
				ref = container_ref(self.host_id, container)
				sent_message = send_message(message=f'{host_label(self.host_id)}{get_text("already_updated", named(ref, container.name))}', reply_markup=out())
				if sent_message:
					save_container_cache(sent_message.chat.id, sent_message.message_id, [container], self.host_id)
				if sent_message and back:
					note_trail(sent_message, [["picked", "CheckUpdate", ref]])
		except Exception as e:
			error(f"Could not check update for {getattr(container, 'name', container_id)} "
				  f"({image_with_tag or '?'}) on {self.alias}: [{e}]")
			if image_with_tag:
				send_message(message=f'{host_label(self.host_id)}{get_text("error_pulling_image", image_with_tag)}', reply_markup=out())

	def delete(self, container_id, container_name):
		try:
			if is_own_container(self.host_id, container_id, container_name):
				return get_text("error_can_not_do_that")
			container = self.client.containers.get(container_id)
			remove_container(container)
			forget_container(self.host_id, container.name)
			return get_text("deleted_container", container_name)
		except Exception as e:
			error(f"Could not delete container {container_name}. Error: [{e}]")
			return failure_text("error_deleting_container", container_name)

	# Each prune returns (message, details, cleaned): the details go out as a
	# file; they are None when it failed and empty when there was nothing to
	# remove, so in neither case is there a file to send. A
	# failure used to return the message alone, which the callers' unpacking
	# turned into a ValueError: the /prune button answered nothing, and a
	# scheduled one only left a line in the log. `cleaned` says whether it
	# removed anything, which a scheduled prune set to report only failures or
	# output needs, and the details, already text, no longer tell.
	def prune_preview(self, collection):
		"""
		What pruning a collection would delete now, as an Unused, or None when
		it cannot be told, which must not stop anyone from pruning.

		Worked out here, because Docker does not say: there is no dry run. It
		is what its prune does, compared against it in the tests on a real one.
		"""
		try:
			return getattr(self, f"_unused_{collection}")(self.client.api)
		except (host_registry.HostUnavailable, requests.exceptions.ConnectionError):
			raise
		except Exception as e:
			debug(f"Could not tell what pruning {collection} would delete: [{e}]")
			return None

	def _unused_containers(self, api):
		stopped = [entry["Names"][0].lstrip("/") for entry in api.containers(all=True) if entry["State"] in ("created", "exited", "dead")]
		return Unused([html.escape(name) for name in sorted(stopped)], len(stopped))

	def _unused_images(self, api):
		used = {entry["ImageID"] for entry in api.containers(all=True)}
		unused = [image for image in api.images() if image["Id"] not in used]
		named = lambda image: (", ".join(tag for tag in image.get("RepoTags") or [] if tag != "<none>:<none>")
								or f"{get_text('prune_unnamed')} ({image['Id'].replace('sha256:', '')[:12]})")
		unused.sort(key=lambda image: -image["Size"])
		return Unused([f"{html.escape(named(image))} · {human_bytes(image['Size'])}" for image in unused], len(unused),
						sum(image["Size"] for image in unused))

	def _unused_networks(self, api):
		# Not only what the "dangling" filter lists: Docker 28 lists there
		# networks that have containers, and its prune leaves alone. As it does,
		# in all of them, the ones that are only a configuration for others.
		used = {name for entry in api.containers(all=True) if entry["State"] in ("running", "paused", "restarting")
				for name in ((entry.get("NetworkSettings") or {}).get("Networks") or {})}
		unused = sorted(network["Name"] for network in api.networks(filters={"dangling": True})
						if network["Name"] not in used and not network.get("ConfigOnly"))
		return Unused([html.escape(name) for name in unused], len(unused))

	def prunes_named_volumes(self):
		"""Whether this Docker's prune takes the volumes with a name too: until 23 it did."""
		return docker.utils.version_lt(self.client.api._version, "1.42")

	def _unused_volumes(self, api):
		# Its prune leaves alone the ones with options —an NFS or CIFS share— and
		# those of any driver but its own.
		unused = [volume for volume in (api.volumes(filters={"dangling": True}) or {}).get("Volumes") or []
				if volume.get("Driver") == "local" and not volume.get("Options")]
		if not self.prunes_named_volumes():
			unused = [volume for volume in unused if "com.docker.volume.anonymous" in (volume.get("Labels") or {})]
			return Unused([], len(unused))
		return Unused([html.escape(volume["Name"]) for volume in unused], len(unused))

	def _unused_builds(self, api):
		if not docker.utils.version_gte(api._version, "1.42"):
			# Asked for with everything else, which reads the whole disk.
			return None
		answer = api._result(api._get(api._url("/system/df"), params={"type": "build-cache"}), True)
		unused = [record for record in answer.get("BuildCache") or [] if not record.get("InUse")]
		return Unused([], len(unused), sum(record.get("Size") or 0 for record in unused))

	def prune_containers(self):
		return self._prune("containers", "prune_containers", "error_prune_containers", lambda docker_client: docker_client.containers.prune(),
							"docker container prune -f", reclaims=True)

	def prune_images(self):
		return self._prune("images", "prune_images", "error_prune_images", lambda docker_client: docker_client.images.prune(filters={'dangling': False}),
							"docker image prune -a -f", reclaims=True)

	def prune_networks(self):
		return self._prune("networks", "prune_networks", "error_prune_networks", lambda docker_client: docker_client.networks.prune(),
							"docker network prune -f", reclaims=False)

	def prune_volumes(self):
		return self._prune("volumes", "prune_volumes", "error_prune_volumes", lambda docker_client: docker_client.volumes.prune(),
							"docker volume prune -f", reclaims=True)

	def prune_builds(self):
		"""
		The build cache: what the daemon keeps from building images on that
		machine. It is not images, so pruning those leaves it where it was, and
		it does not show in `docker images` either. All of it that no build is
		using, as with the images: the untagged part alone is a fraction.
		"""
		return self._prune("builds", "prune_builds", "error_prune_builds", lambda docker_client: docker_client.api.prune_builds(all=True),
							"docker builder prune -a -f", reclaims=True)

	def _prune(self, collection, done_key, error_key, run, command, reclaims):
		"""
		Runs one prune through the host's slow client: `run` takes it and prunes.

		The working client gives up after thirty seconds, and the daemon
		cancels a prune as soon as the client hangs up: on a slow disk with
		gigabytes of old images every attempt was cut short, nothing was freed
		and the next one had just as much to do. A timeout that still runs out
		says so, with the command that does the same on the server, instead of
		pointing at the logs for an error there is nothing to do about.
		"""
		try:
			connection = host_registry.slow_client(self.host_id)
		except host_registry.HostUnavailable:
			connection = self.client
		try:
			pruned = run(connection)
			cleaned = _pruned_anything(pruned)
			if not cleaned:
				# Said as what it is, with no file: "removed, 0 B freed" read
				# as if there had been something to remove.
				debug(f"Nothing to prune in {collection}: [{str(pruned)}]")
				return get_text("prune_nothing", get_text(f"button_{collection}")), "", False
			if not reclaims:
				debug(f"Deleted: [{str(pruned)}]")
				return get_text(done_key), str(pruned), cleaned
			file_size_bytes = sizeof_fmt((pruned or {}).get('SpaceReclaimed') or 0)
			debug(f"Deleted: [{str(pruned)}] - Space reclaimed: {str(file_size_bytes)}")
			return get_text(done_key, str(file_size_bytes)), str(pruned), cleaned
		except requests.exceptions.Timeout as e:
			error(f"Docker did not finish pruning {collection} in time, so it cancelled it. Error: [{e}]")
			return get_text("error_prune_timeout", str(host_registry.SLOW_TIMEOUT_SECONDS // 60), command), None, False
		except docker.errors.APIError as e:
			# The daemon runs one prune at a time. A scheduled one and a /prune
			# can meet, and that is not an error worth reading the logs for.
			if e.status_code == 409 and "already running" in str(e):
				warning(f"Not pruning {collection}: Docker is already running a prune. [{e}]")
				return get_text("error_prune_busy"), None, False
			error(f"An error occurred deleting unused {collection}. Error: [{e}]")
			return failure_text(error_key), None, False
		except Exception as e:
			error(f"An error occurred deleting unused {collection}. Error: [{e}]")
			return failure_text(error_key), None, False

	def execute_command(self, container_id, container_name, command):
		"""
		The command's output and exit code, or None when it could not be run.

		None rather than an error text: returned the same way as the output,
		the error was shown as if it were what the command had printed. The
		output comes as printed, empty when the command printed nothing, so
		the caller can tell that apart from a command that had something to
		say.
		"""
		try:
			container = self.client.containers.get(container_id)
			# Some minimal/distroless images do not ship a shell.
			# Try common shells first and, if none is available, run the command directly.
			for exec_command in (['sh', '-c', command], ['bash', '-c', command]):
				try:
					result = container.exec_run(exec_command)
				except docker.errors.APIError:
					continue
				if not self._is_executable_missing(result, exec_command[0]):
					return self._decode_exec_output(result)
			# No shell available: execute the command tokens directly.
			try:
				direct_command = shlex.split(command)
			except ValueError:
				direct_command = command
			result = container.exec_run(direct_command)
			return self._decode_exec_output(result)
		except Exception as e:
			error(f"Error executing command [{command}] in container {container_name}. Error: [{e}]")
			return None

	def _decode_exec_output(self, result):
		# Whatever the command printed: a byte that is not UTF-8 —a file name
		# in Latin-1, a binary— made a command that had run read as one that
		# could not be.
		output = result.output.decode('utf-8', errors='replace') if result.output else ''
		return output, result.exit_code

	def _is_executable_missing(self, result, executable):
		"""
		Whether the daemon could not start `executable` at all.

		Only the daemon's own refusal counts, naming that executable. Finding
		the words anywhere in the output took a command that ran and printed
		them —a deploy script reporting a service that would not start— for a
		missing shell, and ran it twice more, under bash and then directly.
		"""
		if result.exit_code not in (None, 126, 127):
			return False
		output = (result.output or b'').decode('utf-8', errors='replace').strip()
		named = f'"{executable}"' in output or f'`{executable}`' in output
		if output.startswith("OCI runtime exec failed"):
			return named
		return named and ("executable file not found" in output or "no such file or directory" in output.lower())

# Instantiate the DockerManager
# Managers are cached per host: each one holds a connection, so rebuilding it
# on every command would mean reconnecting constantly.
_managers = {}
_managers_lock = threading.Lock()


def manager(host_id=None):
	"""
	The manager for one host, building it on first use.

	Raises host_registry.HostUnavailable when the host cannot be reached, which
	callers sweeping several hosts catch to skip the ones that are down.
	"""
	host_id = host_id or host_registry.local_host_id()
	# Outside the lock: reaching a host that is not answering takes as long as
	# its timeout, and over ssh longer. Holding the one lock every host shares
	# meant a press on a dead machine stalled the menus of all the others,
	# until the parallel sweeps gave up on them and marked them down too.
	current = host_registry.client(host_id)
	with _managers_lock:
		existing = _managers.get(host_id)
		if existing is not None and existing.client is current:
			return existing
	built = DockerManager(host_id, client=current)
	with _managers_lock:
		existing = _managers.get(host_id)
		if existing is not None and existing.client is current:
			# Another thread built one for the same client meanwhile.
			return existing
		_managers[host_id] = built
		return built


def managers():
	"""A manager per reachable host, skipping the ones that do not answer."""
	built = []
	for entry, _ in host_registry.reachable_hosts():
		try:
			built.append(manager(entry["id"]))
		except host_registry.HostUnavailable as e:
			warning(str(e))
	return built


def forget_manager(host_id):
	"""Drops the cached manager for one host, so its next use reconnects."""
	with _managers_lock:
		_managers.pop(host_id, None)


def forget_managers():
	"""Drops every cached manager, so the next use reconnects."""
	with _managers_lock:
		_managers.clear()


def disconnect_host(host_id):
	"""
	Gives up on one host's connection: its clients are closed and its manager
	forgotten, so the next use of it reconnects.

	Always both, and always only this host. The pair used to be written out at
	every call site with the manager half clearing the whole fleet, so one
	machine failing made every other one reconnect — and reconnecting to an ssh
	host is neither instant nor free. Closing the client empties its pool, so
	nothing reuses a connection that went bad; a request already waiting on one
	is bounded by its own timeout, over ssh too.
	"""
	host_registry.drop(host_id)
	forget_manager(host_id)


def local_manager():
	"""
	The local host's manager, asked for each time.

	A manager built once at import kept the client it started with. Once that
	client was dropped —the local daemon restarting is enough— it went on
	using a closed one, and finding the bot's updater or the architecture
	failed until the bot was recreated.
	"""
	return manager(host_registry.local_host_id())

# Instantiate the PortManager
port_manager = PortManager(local_manager)

_own_container = None
_own_container_lock = threading.Lock()


def own_container():
	"""
	Which container the bot is, as (host_id, container_id, name), or None.

	Resolved once and remembered: a process cannot move to another container
	halfway through its life.

	`own_container.candidates()` reads the ids out of /proc — see that module
	for why mountinfo and not the hostname — and this is where they get
	checked, because only here is there a daemon to ask. A candidate that does
	not resolve is discarded, so a path that merely looked like a container id
	cannot be mistaken for one.

	Always against the **local** daemon: the bot's container exists on the
	machine the bot runs on and nowhere else.

	None means it could not tell. That happens outside a container, and could
	happen on a runtime that lays out /proc differently. Callers fall back to
	CONTAINER_NAME when there is one, and lose the safeguards when there is
	not — which is what start-up warns about.
	"""
	global _own_container
	with _own_container_lock:
		if _own_container is not None:
			return _own_container or None

		local = host_registry.local_host_id()
		unanswered = False
		for candidate in own_container_ids():
			try:
				me = manager(local).client.containers.get(candidate)
			except docker.errors.NotFound:
				debug(f"Candidate {candidate[:12]} is not a container on this daemon")
				continue
			except Exception as e:
				# Not an answer about the candidate: the daemon could not be
				# asked. Remembering this as "not a container" would leave the
				# bot unable to recognise itself for the life of the process —
				# and free to update itself the ordinary way, deleting itself
				# halfway through.
				debug(f"Could not ask the local daemon about {candidate[:12]}: {e}")
				unanswered = True
				continue
			identifier = getattr(me, "id", None)
			name = getattr(me, "name", None)
			# What came back has to be the container that was asked about, and
			# has to look like one. Neither check is paranoia: a daemon that
			# answers something else, or a stand-in that answers everything,
			# would otherwise be believed — and being believed here means every
			# container is treated as the bot and none of them can be managed.
			if not isinstance(identifier, str) or not isinstance(name, str):
				debug(f"Candidate {candidate[:12]} came back as something other than a container")
				continue
			if not identifier.startswith(candidate[:12]):
				debug(f"Candidate {candidate[:12]} resolved to {identifier[:12]}, which is not it")
				continue
			_own_container = (local, identifier, name)
			debug(f"Identified myself as {name} ({identifier[:12]}) on the local host")
			return _own_container

		if unanswered:
			# Asked again next time, when the daemon may be back.
			return None
		# Nothing resolved, and the daemon said so. Remember the failure so the
		# /proc read and the daemon calls are not repeated on every press.
		_own_container = ()
		return None


def forget_own_container():
	"""Drops the resolved identity. For tests."""
	global _own_container
	with _own_container_lock:
		_own_container = None


def is_own_container(host_id=None, container_id=None, container_name=None):
	"""
	Whether the container being acted on is the bot itself.

	By id **and** host. Matching on the name alone is what let a container
	called the same on another machine be mistaken for the bot: on the update
	path that meant pressing update on a remote namesake ran the self-updater
	against the local one.

	`container_id` may be a short id — the references the buttons carry are
	five characters — so it is compared as a prefix, which is what the Docker
	API accepts too.
	"""
	own = own_container()
	if own is None:
		# Could not identify ourselves, so fall back to the name, and only on
		# the local host: without an id, the name is all there is, and a
		# namesake elsewhere must still not be taken for us.
		if not CONTAINER_NAME or container_name != CONTAINER_NAME:
			return False
		return host_id is None or host_id == host_registry.local_host_id()

	own_host, own_id, own_name = own
	if host_id is not None and host_id != own_host:
		return False
	if isinstance(container_id, str) and container_id:
		return own_id.startswith(container_id) or container_id.startswith(own_id)
	# No id to compare: the name, on our own host, is the best that is left.
	return container_name == own_name


def bot_shares_namespace_with(owner, container):
	"""
	Whether the bot lives inside this container's network, IPC, PID or UTS
	namespace — the bot behind gluetun, `network_mode: service:vpn`.

	Updating that container means recreating the bot to follow it into the new
	namespace, and the bot cannot recreate itself halfway through a job: it
	would stop, and nothing would start it again. Left alone instead, it would
	keep running inside a namespace that is gone, without a network to reach
	Telegram by. Without knowing which one it is, any that might be.
	"""
	if owner.host_id != host_registry.local_host_id():
		return False
	try:
		own = own_container()
		bots = [owner.client.containers.get(own[1])] if own else [
			candidate for candidate in owner.client.containers.list(ignore_removed=True)
			if candidate.name == CONTAINER_NAME or might_be_the_bot(owner.host_id, container_image(candidate))]
	except Exception:
		return False
	refs = {f"container:{container.id}", f"container:{container.id[:12]}"}
	return any(((bot.attrs.get("HostConfig") or {}).get(field) or "") in refs for bot in bots for field, _ in _NAMESPACE_HOSTCONFIG_FIELDS)


def own_container_name():
	"""The bot's own container name, however it was found out."""
	own = own_container()
	return own[2] if own else CONTAINER_NAME


def host_alias(host_id):
	"""
	A host's display name, ready to go into a message parsed as HTML.

	Aliases are typed by hand, so one containing `<` would otherwise break the
	parse and the message would never arrive.
	"""
	return html.escape(host_registry.alias(host_id))


def host_line(host_id):
	"""
	Which host something is about, or nothing when there is only one.

	With a single host configured the bot must read exactly as it did before
	hosts existed, so this is empty rather than saying "local" everywhere.
	"""
	return "" if host_registry.is_single_host() else f"🖥️ <b>{host_alias(host_id)}</b>"


def host_label(host_id):
	"""
	What goes before the text of a message about something on a host.

	It is not shown there: whatever the message is, buttons.py puts the host on
	a line of its own, under the first one. It used to go before some, after
	others and on the same line in others, and had to be looked for in each.
	"""
	line = host_line(host_id)
	return f"{line} · " if line else ""


# Containers whose start/stop events are not announced, because an update
# batch is recreating them and will report the outcome in one summary. Keyed by
# (host_id, name); the value is when the hold expires, or None while the update
# is still running.
#
# The expiry exists because the event stream lags behind the API calls: the
# last "started" of a container can arrive a moment after its update returned,
# and releasing the name right then would let exactly that one through.
_held_events = {}
_held_events_lock = threading.Lock()
HELD_EVENTS_GRACE_SECONDS = 30


def hold_container_events(host_id, names):
	"""Stops announcing these containers' events until they are released."""
	with _held_events_lock:
		for name in names:
			_held_events[(host_id, name)] = None


def release_container_events(host_id, names):
	"""Lets these containers' events through again, after a grace period."""
	expiry = time.time() + HELD_EVENTS_GRACE_SECONDS
	with _held_events_lock:
		for name in names:
			if (host_id, name) in _held_events:
				_held_events[(host_id, name)] = expiry


def container_events_held(host_id, name):
	"""
	Whether an event for this container is part of an update batch: "updating"
	while it is being recreated, "settling" for a while after, when the last
	of those events may still arrive, and None otherwise.
	"""
	with _held_events_lock:
		key = (host_id, name)
		if key not in _held_events:
			return None
		expiry = _held_events[key]
		if expiry is not None and expiry <= time.time():
			del _held_events[key]
			return None
		return "updating" if expiry is None else "settling"


class RestartLoopTracker:
	"""
	Turns a container stuck restarting into two messages instead of endless.

	A container with `restart: always` and an image that dies on start goes
	down and up again forever, and each of those is an event the monitor would
	announce. So after THRESHOLD stops within WINDOW_SECONDS it says once that
	the container is in a restart loop, and keeps quiet about it from then on.

	The loop ends one of two ways. The container stays up for STABLE_SECONDS,
	and that is announced as it stabilising. Or it stops and does not come
	back: Docker never waits more than a minute between restarts, so no start
	within GONE_SECONDS of a stop means the loop is over with it down — the
	user stopped it, or an `on-failure:N` gave up — and that is announced as
	the plain stop it is.

	One per host, like the monitor that owns it: names are only unique within
	a daemon.
	"""

	THRESHOLD = 3
	WINDOW_SECONDS = 300
	STABLE_SECONDS = 300
	GONE_SECONDS = 120
	# How long after a kill a stop counts as asked for. Docker sends "kill"
	# when something stops or restarts a container on purpose —`docker stop`,
	# a restart from the bot, a scheduled one— and never when it falls over by
	# itself, which is the only kind of stop a restart loop is made of. As long
	# as a stop can take: a database given two minutes to close was reported as
	# failed, by the very stop it had been asked for.
	KILL_SECONDS = 600
	# Signals that tell a process something more often than they end it: to
	# read its configuration again, to reopen its logs. Some images stop with
	# the second ones, so those count for a moment.
	TELLING_SIGNALS = ("1", "SIGHUP", "HUP")
	MAYBE_TELLING_SIGNALS = ("10", "12", "28", "SIGUSR1", "SIGUSR2", "SIGWINCH")
	MAYBE_TOLD_SECONDS = 60

	def __init__(self, notify, clock=time.time, schedule=None, restarts_itself=None):
		# notify(key, name) announces one of the tracker's own messages.
		self._notify = notify
		# restarts_itself(name) is whether Docker is who brings it back up.
		self._restarts_itself = restarts_itself or (lambda name: True)
		self._clock = clock
		self._schedule = schedule or self._start_timer
		self._lock = threading.Lock()
		self._stops = {}    # name -> recent stop times, oldest first
		self._looping = {}  # name -> the timer waiting on it
		self._killed = {}   # name -> until when a stop counts as asked for

	@staticmethod
	def _start_timer(delay, fn):
		timer = threading.Timer(delay, fn)
		timer.daemon = True
		timer.start()
		return timer

	def should_announce(self, action, name, signal=None, at=None):
		"""
		Whether a start or stop event is announced as usual.

		False for the ones a restart loop is standing in for, including the
		stop that reveals the loop: that one is announced as the loop itself.
		`signal` is the one of a kill, and `at` when it happened, if not now.
		"""
		with self._lock:
			now = self._clock() if at is None else at
			if action == "kill":
				if str(signal) not in self.TELLING_SIGNALS:
					self._killed[name] = now + (self.MAYBE_TOLD_SECONDS if str(signal) in self.MAYBE_TELLING_SIGNALS else self.KILL_SECONDS)
				return True
			if action == "die":
				killed = self._killed.pop(name, None)
				if killed is not None and now <= killed:
					# Stopped or restarted on purpose. Three manual restarts in
					# five minutes, or a task restarting it every minute, were
					# reported as a loop and silenced its notices from then on.
					# Of one in a loop, it is the end of it.
					self._drop(name)
					return True
				if name in self._looping:
					self._wait(name, self.GONE_SECONDS, self._gone)
					return False
				self._forget_quiet(now)
				stops = [t for t in self._stops.get(name, []) if t > now - self.WINDOW_SECONDS]
				stops.append(now)
				self._stops[name] = stops
				if len(stops) < self.THRESHOLD:
					return True
			elif action == "start" and name in self._looping:
				self._wait(name, self.STABLE_SECONDS, self._stable)
				return False
			else:
				return True
		# Asked without the lock: it is a request to the daemon.
		itself = self._restarts_itself(name)
		with self._lock:
			if not itself:
				# A job that cron, or a task, starts every minute: it ends each
				# time, and each is news. Counted from scratch, not to ask at
				# every one.
				self._stops.pop(name, None)
				return True
			self._wait(name, self.GONE_SECONDS, self._gone)
		self._notify("restart_loop", name)
		return False

	def forget(self, name):
		"""
		Starts over with a container: it was updated or removed, it is no longer
		listened to, or whoever stopped it says so. What a loop was waiting on
		came two minutes later as "it has stopped", with it running.
		"""
		if name in self._looping or name in self._stops or name in self._killed:
			with self._lock:
				self._killed.pop(name, None)
				self._drop(name)

	def _drop(self, name):
		"""Forgets its stops and its loop. Called with the lock held."""
		waiting = self._looping.pop(name, None)
		if waiting is not None:
			waiting.cancel()
		self._stops.pop(name, None)

	def stopped_on_purpose(self, name):
		"""
		Whether a stop of this container was asked for: it was killed — by
		`docker stop`, the bot, a task — moments ago. Looked at, not consumed:
		should_announce still needs it.
		"""
		with self._lock:
			killed = self._killed.get(name)
			return killed is not None and self._clock() <= killed

	def _forget_quiet(self, now):
		"""
		Drops what is known about containers that have been quiet for a while.

		Called with the lock held. Otherwise every name that ever stopped, or
		was ever killed, stayed for the life of the process.
		"""
		for name in [n for n, stops in self._stops.items()
						if not stops or stops[-1] <= now - self.WINDOW_SECONDS]:
			del self._stops[name]
		for name in [n for n, until in self._killed.items() if until < now]:
			del self._killed[name]

	def _wait(self, name, delay, then):
		"""Replaces whatever the loop was waiting on. Called with the lock held."""
		previous = self._looping.get(name)
		if previous is not None:
			previous.cancel()
		timer = None

		def fire():
			with self._lock:
				# A later event may have replaced this wait after it fired.
				if self._looping.get(name) is not timer:
					return
				del self._looping[name]
				self._stops.pop(name, None)
			then(name)

		timer = self._schedule(delay, fire)
		self._looping[name] = timer

	def _stable(self, name):
		self._notify("restart_loop_stable", name)

	def _gone(self, name):
		self._notify("stopped_container", name)


def _stream_reader(stream):
	"""The file object a docker-py stream reads from, or None."""
	try:
		return stream._response.raw._fp.fp
	except AttributeError:
		return None


def _keep_alive(stream):
	"""
	Turns on TCP keepalive for an event stream's socket, when it has one.

	An event stream only ever receives. A host that reboots in less time than
	the supervisor takes to look again answers its next ping as if nothing had
	happened, while the old connection is dead on its side with nothing ever
	going to arrive on it. With keepalive the kernel asks, gets a reset, and
	the read fails: the loop reconnects within a minute or so.

	Best effort: a unix socket ignores it, ssh has its own (the image sets
	ServerAliveInterval), and the per-probe timings only exist on Linux.
	"""
	import socket as _socket
	reader = _stream_reader(stream)
	raw = getattr(reader, "raw", None)
	sock = getattr(raw, "_sock", None) or getattr(raw, "sock", None)
	if sock is None or getattr(sock, "family", None) not in (_socket.AF_INET, _socket.AF_INET6):
		return
	try:
		sock.setsockopt(_socket.SOL_SOCKET, _socket.SO_KEEPALIVE, 1)
		for option, value in (("TCP_KEEPIDLE", 30), ("TCP_KEEPINTVL", 10), ("TCP_KEEPCNT", 3)):
			if hasattr(_socket, option):
				sock.setsockopt(_socket.IPPROTO_TCP, getattr(_socket, option), value)
	except OSError as e:
		debug(f"Could not turn on keepalive for an event stream: {e}")


class ActionLines:
	"""
	The "starting…", "stopping…" lines waiting for the notification of what
	they announce, by container.

	The notification comes from Docker's event, on the monitor's thread, and
	used to be a message of its own beside a line that was deleted. It is
	painted on the line instead, by whichever gets to it first: the monitor,
	or the action itself when the monitor will not tell. A line nobody takes
	—muted, or notified somewhere else— goes as it always did.
	"""

	# How long after the action is done its event may still arrive.
	GRACE_SECONDS = 5

	def __init__(self):
		self._lock = threading.Lock()
		self._lines = {}

	def put(self, host_id, name, sent, restart=False):
		if sent:
			# The topic too: a group can have its notifications in one of them
			# and be answering in another.
			place = (str(sent.chat.id), get_reply_thread_id(sent.chat.id))
			with self._lock:
				# Several, when a button is pressed twice or by two admins.
				self._lines.setdefault((host_id, name), []).append((sent, restart, place))

	def take(self, host_id, name, place=None, restart=False):
		"""
		The first line waiting for a container, once; None when there is none,
		or none in `place`, a notice_place(), when given. The line of a restart
		is only for how that restart ends, not for whatever event comes
		meanwhile.
		"""
		with self._lock:
			for sent, restarting, where in self._lines.get((host_id, name), ()):
				if restarting == restart and place in (None, where):
					self._remove(host_id, name, sent)
					return sent
		return None

	def waiting(self, host_id, name):
		"""Whether someone is waiting to be told how what they asked for a container went."""
		with self._lock:
			return (host_id, name) in self._lines

	def withdraw(self, host_id, name, sent):
		"""Takes this very line back. False when its notification is already on it."""
		with self._lock:
			return self._remove(host_id, name, sent)

	def _remove(self, host_id, name, sent):
		waiting = self._lines.get((host_id, name)) or []
		kept = [line for line in waiting if line[0] is not sent]
		if kept:
			self._lines[(host_id, name)] = kept
		else:
			self._lines.pop((host_id, name), None)
		return len(kept) < len(waiting)

	def expire(self, host_id, name, sent, done):
		"""Deletes a line, a while from now, unless its notification takes it first. Or leaves it saying `done`, if it cannot be."""
		def fire():
			if self.withdraw(host_id, name, sent):
				delete_message(sent.message_id, sent.chat.id, left=done)
		timer = threading.Timer(self.GRACE_SECONDS, fire)
		timer.daemon = True
		timer.start()


action_lines = ActionLines()


def notice_chat():
	"""The chat the event notifications go to."""
	return notification_channel() or TELEGRAM_GROUP


@contextlib.contextmanager
def outside_of_the_answer():
	"""What is sent inside goes to its chat's own topic, and not to the one being answered."""
	answering = getattr(_reply_context, "chat_id", None), getattr(_reply_context, "thread_id", None)
	_reply_context.chat_id = _reply_context.thread_id = None
	try:
		yield
	finally:
		_reply_context.chat_id, _reply_context.thread_id = answering


def notice_place():
	"""The chat and the topic the event notifications go to."""
	with outside_of_the_answer():
		return str(notice_chat()), get_reply_thread_id(notice_chat())


class OwnRestarts:
	"""
	The restarts the bot is doing.

	Docker tells each as a stop and a start, and that was two notifications for
	one thing. The monitor leaves both out, and whoever restarted it says, once,
	that it did: see tell_restart.
	"""

	def __init__(self):
		self._lock = threading.Lock()
		# (host, name) -> its restarts: the events each has still to see, and
		# until when it waits for them. The event stream lags behind the call.
		self._restarts = {}

	def begin(self, host_id, name):
		restart = {"events": ("die", "start"), "until": None}
		with self._lock:
			going = [other for other in self._restarts.get((host_id, name), ()) if self._waits(other)]
			self._restarts[(host_id, name)] = going + [restart]
		return restart

	@staticmethod
	def _waits(restart):
		return bool(restart["events"]) and (restart["until"] is None or restart["until"] > time.monotonic())

	def covers(self, host_id, name, action):
		"""Whether an event is the stop or the start of one of them. Once each: what comes after is news."""
		with self._lock:
			for restart in self._restarts.get((host_id, name), ()):
				if self._waits(restart) and action in restart["events"]:
					# With the start seen no stop is to come: it was not running.
					restart["events"] = ("start",) if action == "die" else ()
					return True
		return False

	def done(self, restart):
		with self._lock:
			restart["until"] = time.monotonic() + HELD_EVENTS_GRACE_SECONDS

	def failed(self, restart):
		"""From now on its events are told. Whether its stop had been left out, and is still to be told."""
		with self._lock:
			stopped = restart["events"] == ("start",)
			restart["events"] = ()
		return stopped


own_restarts = OwnRestarts()


def named(ref, name):
	"""A container's name in a text. It opens its /info when it is known which one it is: `ref` is None when not."""
	return buttons.link(name, _opens_info(ref)) if ref else html.escape(str(name))


def answer_in_place(ref, name, key, restart=False):
	"""Says how it went to whoever asked for something of a container, on the line saying it was being done."""
	host_id = ref_host(ref)
	replace_message(action_lines.take(host_id, name, restart=restart), f"{host_label(host_id)}{get_text(key, named(ref, name))}")


def tell_in_place(ref, name, labels, key, asked=False, restart=False):
	"""
	Says what the bot has just done to a container that the monitor does not
	tell by itself, where its notifications go. Muted, or with notifications
	that leave it out, only whoever `asked` for this very container is told.
	Without a sound: what makes it, when something fails, is the error.
	"""
	host_id = ref_host(ref)
	message = f"{host_label(host_id)}{get_text(key, named(ref, name))}"
	with sounding(False):
		if not is_muted() and not notification_level(host_id, name, labels)[0]:
			with outside_of_the_answer():
				replace_message(action_lines.take(host_id, name, notice_place(), restart=restart), message,
								send=lambda text: send_message_to_notification_channel(message=text))
		elif asked:
			answer_in_place(ref, name, key, restart=restart)


def tell_restart(restart, ref, name, labels, went_well, asked=False):
	"""
	Ends a restart of own_restarts and says how it went: that it restarted or,
	when it did not come back, that it stopped, which the monitor had left out.
	"""
	if went_well:
		own_restarts.done(restart)
	elif not own_restarts.failed(restart):
		return
	tell_in_place(ref, name, labels, "restarted_container" if went_well else "stopped_container", asked, restart=True)


@contextlib.contextmanager
def told_as_one_restart(ref, name, labels, asked=False):
	"""Around restarting a container: it is told as that, and not as a stop and a start."""
	restart = own_restarts.begin(ref_host(ref), name)
	try:
		yield
	except Exception:
		tell_restart(restart, ref, name, labels, went_well=False, asked=asked)
		raise
	tell_restart(restart, ref, name, labels, went_well=True, asked=asked)


# How long after a container starts Docker may take to note that it did. A few
# milliseconds; more on a busy machine.
START_NOTED_LATE_SECONDS = 0.5

class DockerEventMonitor:
	"""
	Watches one host's event stream and reports containers starting and
	stopping.

	One instance per host: client.events() blocks, so it needs a thread of its
	own, and a host going away must not take the others' streams with it.
	"""

	# Reconnection backs off up to this, and never gives up. 4.x stopped after
	# five failures, which on a remote host that is briefly unreachable would
	# mean its events stay silent until the bot is restarted.
	MAX_BACKOFF_SECONDS = 300

	# How far back a reconnection asks the daemon to replay what it missed.
	# Enough for a dropped connection; a host that was gone for longer comes
	# back with a burst of stale "started" and "stopped" nobody wants.
	MAX_REPLAY_SECONDS = 600

	def __init__(self, host_id):
		self.host_id = host_id
		# The URL its events come from, for telling when the host moved.
		self._url = (host_registry.host(host_id) or {}).get("url")
		self._stop = threading.Event()
		# Set to cut the wait before the next reconnection short.
		self._retry_now = threading.Event()
		self._stream = None
		self._stream_lock = threading.Lock()
		# The newest event seen, in nanoseconds, so a reconnection can ask
		# for what came after it and skip what it had already reported.
		self._last_event_ns = None
		# The newest event the previous connection reported: what a replay
		# up to it would repeat.
		self._replay_until = None
		# When its stream was first open, for a reconnection with no event to
		# go by: on a quiet host, what happened meanwhile was never told.
		self._listening_since = None
		# While what is replayed arrives, when the stream was opened again.
		self._replaying_before = None
		self.thread = None
		self.restart_loops = RestartLoopTracker(
			lambda key, name: self._announce(get_text(key, self._named(name)), about="loop", name=name,
											**self._offer(self._ids.get(name), name, "stop") if key == "restart_loop" else {}),
			restarts_itself=self._restarts_itself)
		# The id of each container seen starting or stopping, for the notices
		# that only know its name.
		self._ids = {}
		# Names whose healthcheck is failing, announced once each: the next
		# news about them is that they are healthy again. And when each was
		# last killed for running out of memory, which arrives as an event of
		# its own, usually just before the stop it causes. Both forgotten when
		# the container is removed.
		self._unhealthy = set()
		self._oom = {}
		# Stops that read as a kill nobody asked for, held in case the "oom"
		# that explains them comes just after: name -> (the timer that sends
		# them anyway, their message, the rest of what _announce takes).
		self._held_deaths = {}
		self._held_lock = threading.Lock()
		self._schedule = RestartLoopTracker._start_timer

	@property
	def alias(self):
		return host_registry.alias(self.host_id)

	@property
	def listening(self):
		"""Whether a stream is open right now."""
		with self._stream_lock:
			return self._stream is not None

	def stop(self):
		"""
		Asks the monitor to finish, closing the stream it is blocked on, and
		the host's client with it: a host that is paused or removed has no use
		for a connection left open, and over ssh that is a process.
		"""
		self._stop.set()
		self._retry_now.set()
		self.reset_stream()
		host_registry.drop(self.host_id)

	def retry_now(self):
		"""
		Reconnects without waiting out the backoff, because the host answers
		again. After a long outage the wait is five minutes, and the host's
		notifications would arrive that much after the news that it is back.
		"""
		self._retry_now.set()

	def reset_stream(self):
		"""
		Closes the open stream, so the loop reconnects.

		Closing the stream itself and not the client: closing a client only
		empties its pool of idle connections, and the one the stream reads
		from is never idle. A host that rebooted or lost power without closing
		the connection left the monitor reading a socket nothing would ever
		write to again, silent until the bot was restarted.
		"""
		with self._stream_lock:
			stream, self._stream = self._stream, None
		if stream is not None:
			try:
				stream.close()
			except Exception as e:
				# docker-py cannot cancel a stream over ssh: close() fails
				# looking for a socket the ssh transport does not have. The
				# transport leaves itself on the pipe it reads from, and
				# closing it ends the ssh process, which ends the read.
				channel = getattr(_stream_reader(stream), "channel", None)
				if channel is None:
					debug(f"Event monitor ({self.alias}): closing the stream: {e}")
					return
				try:
					channel.close()
				except Exception as ssh_error:
					debug(f"Event monitor ({self.alias}): closing the ssh stream: {ssh_error}")

	def detectar_eventos_contenedores(self):
		url = (host_registry.host(self.host_id) or {}).get("url")
		if url != self._url:
			# Its host was moved to another URL, and the supervisor has not yet
			# put a monitor of its own there. Asking the new daemon for what
			# came after the last event of the old one announced its last ten
			# minutes as news: it starts from now instead.
			self._url = url
			self._last_event_ns = self._listening_since = None
		client = host_registry.client(self.host_id)
		since = self._last_event_ns // 1_000_000_000 if self._last_event_ns is not None else self._listening_since
		if since is not None:
			since = max(since, int(time.time()) - self.MAX_REPLAY_SECONDS)
		# Only what _handle_event reads: the daemon drops the rest before it is
		# sent, instead of the bot receiving and decoding it to throw it away.
		filters = {"type": ["container"], "event": list(MONITORED_EVENTS)}
		stream = (client.events(decode=True, since=since, filters=filters) if since
				  else client.events(decode=True, filters=filters))
		# Only what is replayed can be a repeat: what the last connection had
		# already reported. Comparing every live event against the newest one
		# seen dropped real ones, since Docker does not deliver events strictly
		# in time order —a compose project starting its services in parallel
		# is enough— nor does a clock that NTP sets back.
		self._replay_until = self._last_event_ns
		self._replaying_before = time.time() if since else None
		self._listening_since = self._listening_since or int(time.time())
		_keep_alive(stream)
		with self._stream_lock:
			if self._stop.is_set():
				stream.close()
				return
			self._stream = stream
		try:
			for event in stream:
				if self._stop.is_set():
					return
				self._handle_event(event)
		finally:
			with self._stream_lock:
				if self._stream is stream:
					self._stream = None

	def _handle_event(self, event):
		"""Reports one event from the stream, when it is one worth reporting."""
		stamp = event.get("timeNano") or (event.get("time") or 0) * 1_000_000_000
		if stamp:
			if self._replay_until is not None and stamp <= self._replay_until:
				# Replayed after a reconnection, and already reported.
				return
			self._last_event_ns = max(self._last_event_ns or 0, stamp)
		# When it happened, for what comes replayed: said as if it were now,
		# three failures of the last ten minutes were also a restart loop.
		at = stamp / 1_000_000_000 if stamp else None
		if at is None or self._replaying_before is None or at >= self._replaying_before:
			at = self._replaying_before = None

		# Only process container events
		event_type = event.get('Type', '')
		if event_type != 'container':
			return

		# Support both 'Action' (Docker Desktop/newer) and 'status' (Docker Engine/older) formats
		action = event.get('Action', '') or event.get('status', '')
		actor = event.get('Actor', {})
		attributes = actor.get('Attributes', {})
		container_name = attributes.get('name', '')

		container_id = actor.get('ID') or event.get('id')

		# The bot's own doing, and nothing the user asked to hear about: the
		# updater that recreates the bot, and the helper that tells Unraid
		# about an update. The updater by name, which every version has given
		# it; the helper by its label, which comes with each of its events.
		if container_name == UPDATER_CONTAINER_NAME or unraid.is_helper(container_name, attributes):
			return

		# The container's labels come inside the event, so this asks the
		# daemon nothing. "none" stops here, before anything is worked out or
		# fetched; "problems" goes on, so the restart loops and the stops held
		# for an oom still see every event, and drops what is not one below.
		level, _label = notification_level(self.host_id, container_name, attributes)
		if level == "none":
			# Nor what was being waited for since before it was silenced.
			self.restart_loops.forget(container_name)
			return

		if action == "kill":
			# Never announced, but it is what tells a stop that was asked for
			# from one that was not.
			self.restart_loops.should_announce(action, container_name, signal=attributes.get("signal"), at=at)
			return
		if action == "oom":
			if not self._release_death(container_name, oom=True):
				self._oom[container_name] = time.time()
			return
		if action in ("start", "die"):
			self._ids[container_name] = container_id
		if action == "destroy":
			self._ids.pop(container_name, None)
			self._unhealthy.discard(container_name)
			self._oom.pop(container_name, None)
			self.restart_loops.forget(container_name)
			for about in ("loop", "health"):
				forget_kept((self.host_id, about, container_name))
			return

		held = container_events_held(self.host_id, container_name)
		if held == "updating":
			debug(f"{action} of {container_name} omitted because an update batch will summarise it")
			if action in ("start", "die"):
				self.restart_loops.forget(container_name)
			elif action.startswith("health_status"):
				# It is another container from here on.
				self._unhealthy.discard(container_name)
			return

		message = None
		detail = None
		status = None
		may_be_oom = False
		# Whether it is news a "problems" container still gets: a failure, or
		# the end of one. Every health message is one of those.
		problem = False
		if action == "start":
			message = get_text("started_container", self._named(container_name, container_id))
		elif action == "die":
			message, detail, may_be_oom, problem = self._death_message(container_name, attributes, container_id)
		elif action == "create" and store.get("bot.extended_messages"):
			message = get_text("created_container", self._named(container_name, container_id))
		elif action.startswith("health_status"):
			status = action.split(":", 1)[1].strip() if ":" in action else attributes.get("health_status", "")
			message, detail = self._health_message(container_name, status, container_id)
			problem = True

		if not message:
			return

		if held and not problem and not action_lines.waiting(self.host_id, container_name):
			# The last of the update's own events. Not a failure, nor what
			# someone has asked for since: half a minute of those was lost.
			debug(f"Message [{message}] omitted because an update batch will summarise it")
			self.restart_loops.forget(container_name)
			return

		own_restart = action in ("start", "die") and own_restarts.covers(self.host_id, container_name, action)
		if action in ("start", "die") and not self.restart_loops.should_announce(action, container_name, at=at):
			debug(f"Message [{message}] omitted because {container_name} is in a restart loop")
			return

		if level == "problems" and not problem:
			# Without a log line: writing one is most of what an event costs,
			# and saying nothing is what the user chose for these.
			return

		# A stop still held goes before whatever came after it.
		self._release_death(container_name)
		if own_restart:
			# Told by whoever is restarting it, as one thing.
			return
		notice = {"detail": detail, "at": at}
		if problem and (action == "die" or status == "unhealthy"):
			notice.update(self._offer(container_id, container_name, "run" if action == "die" else "restart"))
		if status is not None:
			notice.update(about="health", name=container_name)
		if may_be_oom:
			self._hold_death(container_name, message, notice)
			return

		# Muted, it is not announced: the line is for the action to answer on.
		# Nor is it for a problem, which is sent, to make a sound.
		over = (action_lines.take(self.host_id, container_name, notice_place())
				if action in ("start", "die") and not problem and not is_muted() and not self._stop.is_set() else None)
		with sounding(problem):
			self._announce(message, over=over, **notice)

	# How long after an "oom" event the stop that follows is put down to it.
	OOM_SECONDS = 30

	# How long a kill nobody asked for waits for an "oom" that would explain
	# it. Docker sends the two as separate events, and on a loaded machine
	# the "oom" can come after the stop: in Docker 29.4.3, 15 times in 365, up
	# to 55 ms after. State.OOMKilled is set by that same event, so reading it
	# when the stop arrives is a race, not an answer.
	OOM_WAIT_SECONDS = 2

	def _death_message(self, name, attributes, container_id):
		"""
		What to say about a container that stopped, the log lines to show,
		whether it may still turn out to have run out of memory, and whether
		it is a problem: not when it was asked for or ended with 0.

		"Stopped" said nothing about why. Asked for —`docker stop`, the bot, a
		task— is still that. Otherwise the exit code says it: 0 is a process
		that finished, anything else one that failed, shown with what it last
		wrote. Out of memory is told apart, because the fix is a different one:
		known when its "oom" came first, still possible on a 137 (SIGKILL).
		"""
		oom, shown = self._oom.pop(name, None), self._named(name, container_id)
		if oom is not None and time.time() - oom <= self.OOM_SECONDS:
			return get_text("container_oom", shown), None, False, True
		if self.restart_loops.stopped_on_purpose(name):
			return get_text("stopped_container", shown), None, False, False
		code = str(attributes.get('exitCode', '')).strip()
		if code in ("", "0"):
			return get_text("container_finished" if code == "0" else "stopped_container", shown), None, False, False
		return (get_text("container_failed", shown, describe_exit_code(code)), self._last_logs(container_id),
				code == "137", True)

	def _offer(self, container_id, name, action):
		"""
		What a notice of something wrong lets do about it, for _announce: read
		the log, and `action`. Not in a channel, where a press says nothing of
		who made it, and the bot takes none.
		"""
		if not container_id or notification_channel():
			return {}
		ref = make_ref(self.host_id, container_id)
		markup = InlineKeyboardMarkup(row_width=2)
		markup.add(InlineKeyboardButton(get_text("start_cmd_logs"), callback_data=f"noticeLogs|{ref}"),
					InlineKeyboardButton(get_text(CONTAINER_ACTIONS[action]), callback_data=f"act|{action}|{ref}",
										style=buttons.GREEN if action == "run" else None))
		return {"offer": (ref, name, markup)}

	def _named(self, name, container_id=None):
		"""A container's name for a notice, by the id its event brought or the last one it had: without either, it opens nothing."""
		container_id = container_id or self._ids.get(name)
		return named(make_ref(self.host_id, container_id) if container_id else None, name)

	def _hold_death(self, name, message, notice):
		"""
		Holds the stop of a container killed for no reason given yet, for
		OOM_WAIT_SECONDS: an "oom" in that time sends it as running out of
		memory, anything else about the container sends it as it is, and so
		does the end of the wait. Only this one waits; the monitor goes on.
		"""
		timer = None

		def fire():
			with self._held_lock:
				# Sent, or replaced, before it fired.
				if self._held_deaths.get(name, (None,))[0] is not timer:
					return
				del self._held_deaths[name]
			self._announce(message, **notice)

		with self._held_lock:
			timer = self._schedule(self.OOM_WAIT_SECONDS, fire)
			self._held_deaths[name] = (timer, message, notice)

	def _release_death(self, name, oom=False):
		"""
		Sends the stop held for this container now, if there is one: as running
		out of memory when that is what came, as it read otherwise. Whether
		there was one.
		"""
		with self._held_lock:
			held = self._held_deaths.pop(name, None)
		if held is None:
			return False
		timer, message, notice = held
		timer.cancel()
		if oom:
			# What it last wrote says nothing of this one.
			message, notice = get_text("container_oom", self._named(name)), {**notice, "detail": None}
		self._announce(message, **notice)
		return True

	def _health_message(self, name, status, container_id):
		"""
		What to say when a healthcheck changes, or (None, None).

		Docker reports every change, and only changes: "healthy" on every
		start is not news, and is announced only when it ends a failure that
		was. A failure is announced once, with what the check last said.
		"""
		if status == "unhealthy":
			if name in self._unhealthy:
				return None, None
			self._unhealthy.add(name)
			return get_text("container_unhealthy", self._named(name, container_id)), self._last_health_output(container_id)
		if status == "healthy" and name in self._unhealthy:
			self._unhealthy.discard(name)
			return get_text("container_healthy_again", self._named(name, container_id)), None
		return None, None

	def _restarts_itself(self, name):
		"""Whether Docker brings this container back when it stops. Taken for granted when it cannot be told."""
		container = self._inspect(self._ids.get(name)) if self._ids.get(name) else None
		if container is None:
			return True
		policy = (container.attrs.get("HostConfig") or {}).get("RestartPolicy") or {}
		return policy.get("Name") not in ("", "no")

	def _inspect(self, container_id):
		try:
			return host_registry.client(self.host_id).containers.get(container_id)
		except Exception as e:
			debug(f"Event monitor ({self.alias}): could not read {container_id}: {e}")
			return None

	def _last_logs(self, container_id):
		"""The last lines a container wrote, ready for the message, or None."""
		container = self._inspect(container_id) if container_id else None
		if container is None:
			return None
		# Of the run that has just ended, and not of the ones before it, which
		# read as part of the same failure. Unless it is up again already: what
		# it says of its start is then of the next one. From a little before
		# that start: up to Docker 26 it is noted once the process is already
		# running, and what one that fails at once writes came out as older.
		state = (container.attrs or {}).get("State") or {}
		started = None if state.get("Running") or state.get("Restarting") else _parse_docker_time(state.get("StartedAt"))
		try:
			raw = container.logs(tail=EVENT_LOG_LINES, stdout=True, stderr=True, **({"since": started.timestamp() - START_NOTED_LATE_SECONDS} if started else {}))
		except Exception as e:
			debug(f"Event monitor ({self.alias}): could not read the logs of {container_id}: {e}")
			return None
		excerpt = log_excerpt(raw.decode("utf-8", errors="replace") if isinstance(raw, bytes) else str(raw))
		return folded(get_text("container_last_logs"), excerpt) if excerpt else None

	def _last_health_output(self, container_id):
		"""What the failing healthcheck last printed, when it printed anything."""
		container = self._inspect(container_id) if container_id else None
		if container is None:
			return None
		entries = ((container.attrs.get('State') or {}).get('Health') or {}).get('Log') or []
		output = entries[-1].get('Output') if entries and isinstance(entries[-1], dict) else None
		excerpt = log_excerpt(output) if output else None
		return folded(get_text("container_last_check"), excerpt) if excerpt else None

	def _problem(self, message, at=None):
		"""
		The notice of something wrong, or no longer: under its title and on one
		line, the host, what the text says there —the exit code— and how long
		ago, for whoever reads it later. Whatever else it says goes below.
		"""
		head, _, rest = message.partition("\n")
		fact, _, said = rest.partition("\n")
		facts = " · ".join(filter(None, (host_line(self.host_id), fact,
										time_ago(at or time.time(), datetime.fromtimestamp(at or time.time()).strftime("%H:%M")))))
		return "\n".join(filter(None, (head, facts[0].upper() + facts[1:], said)))

	def _announce(self, message, detail=None, over=None, offer=None, at=None, about=None, name=None):
		"""
		Sends one of this host's container notifications. False when it failed.

		`over` is the "stopping…" line of whoever asked for what this tells:
		it becomes the notification. `offer` is what _offer gives for it, and
		`at` when it happened, when it was not now. `about`, with the `name` of
		the container, is what it says something of that goes on —its health, a
		restart loop— and is said once: muted, it waits for the mute to end.

		Every key that reaches here is a single statement, so the host goes at
		the end of it — before the detail, a block of log lines, when there is
		one. And this is where most of these arrive from, which is what stays
		in the chat.
		"""
		if self._stop.is_set():
			return True
		if about and is_muted():
			at, silent = at or time.time(), sends_silently()
			def later():
				with sounding(not silent):
					self._announce(message, detail, offer=offer, at=at)
			keep_or_cancel((self.host_id, about, name), later)
			debug(f"Message [{message}] kept until the mute ends")
			return True
		if sends_silently():
			message = f"{host_label(self.host_id)}{message}"
		else:
			message = self._problem(message, at)
		if detail:
			message = f"{message}\n{detail}"
		try:
			if is_muted():
				debug(f"Message [{message}] omitted because muted")
				return True
			if over:
				replace_message(over, message, send=lambda text: send_message_to_notification_channel(message=text))
			elif offer:
				ref, name, markup = offer
				sent = send_message_to_notification_channel(message=message, reply_markup=markup)
				if sent:
					# Its name, for a press after it has been recreated.
					save_container_refs(sent.chat.id, sent.message_id, [(ref, name)])
			else:
				send_message_to_notification_channel(message=message)
			return True
		except Exception as e:
			error(f"Could not send notification [{message}]. Error: [{e}]")
			return False

	def _event_loop_with_retry(self):
		"""
		Keeps the stream alive, backing off after each failure.

		Failures are logged in full the first few times and then only
		occasionally: a host that stays down would otherwise fill the log with
		the same line every five minutes.
		"""
		failures = 0
		while not self._stop.is_set():
			try:
				debug(f"Event monitor ({self.alias}): starting event listener...")
				self.detectar_eventos_contenedores()
				if self._stop.is_set():
					break
				debug(f"Event monitor ({self.alias}): event stream ended unexpectedly, restarting...")
			except Exception as e:
				if self._stop.is_set():
					break
				failures += 1
				if failures <= 3 or failures % 10 == 0:
					error(f"Event monitor ({self.alias}) error #{failures}: [{e}]")
			else:
				failures = 0

			# Force a fresh connection on the next attempt.
			host_registry.drop(self.host_id)
			backoff = min(5 * (2 ** min(failures, 6)), self.MAX_BACKOFF_SECONDS) if failures else 5
			self._retry_now.wait(backoff)
			self._retry_now.clear()
			if self._stop.is_set():
				break
		debug(f"Event monitor ({self.alias}) stopped")

	def demonio_event(self):
		"""Start event daemon in a background thread."""
		self.thread = threading.Thread(target=self._event_loop_with_retry, daemon=True)
		self.thread.start()
		debug(f"Event monitor daemon started for {self.alias}")
		return self.thread


class HostAvailability:
	"""
	Says when a remote host stops answering, and when it answers again.

	Without it a machine that went down took its notifications with it and
	nothing said so: its event stream only wrote to the log, and the user found
	out the next time they tried to do something there.

	Remote hosts only. The one behind the local socket is the daemon the bot
	itself runs on: without Docker's live-restore, a daemon that stops takes
	the bot down with it and there is nobody left to say so, and with it, a
	restart is over in seconds.

	Fed by the event monitor supervisor, which already asks every host whether
	it answers every RECONCILE_SECONDS.
	"""

	# How long a host has to go without answering before it is announced. A
	# Docker restart or a blip in the network is over well before this.
	DOWN_AFTER_SECONDS = 120

	def __init__(self):
		# {host_id: (since, reason)} for every watched host failing right now.
		self._failing = {}
		# {host_id: since} for the ones announced as down.
		self._announced = {}
		# {host_id: seconds it was down} for recoveries that came while muted.
		# Said once the mute ends: the user heard it go down, and silence
		# afterwards would read as still down.
		self._pending_back = {}
		# {host_id: when, on the monotonic clock} for the last return of each.
		self._came_back = {}

	def tells_return(self, host_id, since):
		"""
		Whether the return of a host that failed someone at `since`, on the
		monotonic clock, is said here: because it was announced as down, and
		will be or has just been announced as back.
		"""
		return host_id in self._announced or host_id in self._pending_back or self._came_back.get(host_id, 0) >= since

	@staticmethod
	def watched(entry):
		"""Whether a host's outages are announced: remote and not paused."""
		url = entry.get("url") or host_registry.LOCAL_SOCKET_URL
		return not entry.get("paused") and not url.startswith("unix://")

	def update(self, statuses, now=None):
		"""
		Takes one round of answers, as {host_id: (ok, reason)} for the watched
		hosts, and announces what changed.

		A host missing from the round —removed, paused— is forgotten without
		a word: whoever did that knows.
		"""
		now = time.time() if now is None else now
		for book in (self._failing, self._announced, self._pending_back):
			for host_id in [h for h in book if h not in statuses]:
				book.pop(host_id)
		muted = is_muted()
		for host_id, (ok, reason) in statuses.items():
			if ok:
				self._failing.pop(host_id, None)
				since = self._announced.pop(host_id, None)
				if since is not None:
					self._pending_back[host_id] = now - since
					self._came_back[host_id] = time.monotonic()
				continue
			# Down again before its recovery could be told: that is old news.
			self._pending_back.pop(host_id, None)
			since = self._failing.get(host_id, (now, ""))[0]
			self._failing[host_id] = (since, reason)
			if host_id in self._announced or now - since < self.DOWN_AFTER_SECONDS or muted:
				continue
			self._announced[host_id] = since
			debug(f"Host {host_registry.alias(host_id)} has not answered for {int(now - since)} s ({reason}): announcing it")
			self._send(get_text("host_down", host_alias(host_id),
								time_ago(since, get_text("info_ago", human_duration(now - since))), reason_text(reason)))
		if muted:
			return
		for host_id, downtime in list(self._pending_back.items()):
			debug(f"Host {host_registry.alias(host_id)} answers again after {int(downtime)} s: announcing it")
			self._send(get_text("host_back", host_alias(host_id), human_duration(downtime)))
		self._pending_back.clear()

	def _send(self, message):
		try:
			send_message_to_notification_channel(message=message)
		except Exception as e:
			error(f"Could not send notification [{message}]. Error: [{e}]")


class EventMonitorSupervisor:
	"""
	Keeps one event monitor running per configured host.

	Hosts can be added and removed from /settings while the bot is running, so
	something has to notice and start or stop the matching stream. Reconciling
	on a timer rather than on a signal keeps it simple and self-healing: a
	monitor that died for good is picked up on the next pass.
	"""

	RECONCILE_SECONDS = 30

	def __init__(self):
		self._monitors = {}
		# The URL each monitor was started on. A host keeps its id when its URL
		# changes, and its stream would otherwise stay on the old daemon.
		self._urls = {}
		self._lock = threading.Lock()
		self.availability = HostAvailability()

	def reconcile(self):
		"""
		Starts monitors for new hosts, stops them for removed ones, and brings
		back any that died or went deaf. A host that now has another URL counts
		as removed and added: its stream is started again, on the new one.
		"""
		configured = {entry["id"]: entry.get("url") for entry in host_registry.hosts()}
		with self._lock:
			for host_id in [h for h in self._monitors if h in configured and self._urls.get(h) != configured[h]]:
				debug(f"Host {host_id} has a new URL: starting its event monitor again on it")
				self._monitors.pop(host_id).stop()
			for host_id in set(configured) - set(self._monitors):
				monitor = DockerEventMonitor(host_id)
				self._monitors[host_id] = monitor
				self._urls[host_id] = configured[host_id]
				monitor.demonio_event()
			for host_id in set(self._monitors) - set(configured):
				debug(f"Host {host_id} is gone: stopping its event monitor")
				self._monitors.pop(host_id).stop()
				self._urls.pop(host_id, None)
			for host_id, monitor in list(self._monitors.items()):
				if monitor.thread is not None and not monitor.thread.is_alive():
					# Its loop never gives up, so a dead thread means something
					# escaped it; a new monitor carries on where it left off.
					warning(f"Event monitor ({monitor.alias}) had stopped: starting it again")
					replacement = DockerEventMonitor(host_id)
					replacement._last_event_ns = monitor._last_event_ns
					self._monitors[host_id] = replacement
					replacement.demonio_event()
			monitors = list(self._monitors.values())
		self._check_hosts(monitors)

	def _check_hosts(self, monitors):
		"""
		Asks every host whether it answers, and acts on it.

		A stream over tcp that the other end dropped without closing —a reboot,
		a power cut— looks exactly like a quiet one: nothing arrives either
		way. Asking the daemon tells them apart, and the stream is reconnected.
		ssh needs this less, its own keepalive ends the connection, but asking
		costs the same.

		A monitor waiting to reconnect to a host that answers again stops
		waiting. And the answers go to the availability, which says when a
		remote host goes down and comes back.
		"""
		if not monitors:
			self.availability.update({})
			return
		entries = {m.host_id: host_registry.host(m.host_id) for m in monitors}
		statuses = host_registry.status_snapshot(entries=[e for e in entries.values() if e])
		for monitor in monitors:
			ok, reason = statuses.get(monitor.host_id, (True, ""))
			listening = monitor.listening
			if listening and not ok:
				debug(f"Event monitor ({monitor.alias}): host not answering ({reason}), reconnecting")
				monitor.reset_stream()
			elif ok and not listening:
				monitor.retry_now()
		self.availability.update({host_id: statuses[host_id] for host_id, entry in entries.items()
									if entry and host_id in statuses and HostAvailability.watched(entry)})

	def forget_loop(self, host_id, name):
		"""Ends the restart loop of a container stopped while Docker was waiting to start it again, of which there is no event."""
		with self._lock:
			monitor = self._monitors.get(host_id)
		if monitor is not None:
			monitor.restart_loops.forget(name)

	def _supervise(self):
		while True:
			try:
				self.reconcile()
			except Exception as e:
				error(f"Event monitor supervisor error: [{e}]")
			time.sleep(self.RECONCILE_SECONDS)

	def start(self):
		"""Brings up a monitor per host and keeps watching for changes."""
		self.reconcile()
		thread = threading.Thread(target=self._supervise, daemon=True)
		thread.start()
		return thread


event_monitors = EventMonitorSupervisor()


def update_interval_hours():
	"""
	The interval between update checks, falling back to 4 h when what is stored
	is not a usable number — a hand edit, or a "nan" typed before 5.0.0_RC7.
	"""
	try:
		return as_interval_hours(store.get("bot.check_update_every_hours"))
	except (TypeError, ValueError):
		return 4.0

# How long a cron of the update times can be. The cron travels in the callback
# data of the button that removes it, and that has to fit in Telegram's 64 bytes
# with the callback's name in front.
MAX_UPDATE_TIME_LENGTH = 32

# How many update times can be kept. Each is a button on its screen, and past a
# handful the checks are better described by an interval or by a single cron.
MAX_UPDATE_TIMES = 12

def is_update_time(cron):
	"""
	Whether `cron` can be one of the update times: a cron /schedule would take,
	short enough for its button, and not @reboot, which is not a time of day.
	"""
	return (isinstance(cron, str) and len(cron) <= MAX_UPDATE_TIME_LENGTH
			and cron != "@reboot" and is_valid_cron(cron))

def kept_update_times():
	"""
	Every usable update time stored, in force or not: they are kept while the
	interval is chosen, for when fixed times are chosen again.
	"""
	times = store.get("bot.check_update_times")
	if not isinstance(times, list):
		return []
	usable = []
	for cron in times:
		if not is_update_time(cron):
			continue
		# A file edited by hand is read as the bot would have written it.
		cron = normalize_update_time(cron)
		if cron not in usable:
			usable.append(cron)
	return sort_update_times(usable)[:MAX_UPDATE_TIMES]

def update_check_times():
	"""
	The crons the update check runs at, or an empty list when it runs every so
	many hours instead.

	The two are one choice and never add up: at fixed times the interval is not
	used at all. A mode of "times" with no usable time left, after a hand edit,
	falls back to the interval rather than never checking again.
	"""
	if store.get("bot.check_update_mode") != "times":
		return []
	return kept_update_times()

def check_by_interval():
	"""
	Puts the interval in force. From fixed times it counts from now, as the
	wait does once it sees the change, a minute later at most.
	"""
	global _interval_since
	if store.get("bot.check_update_mode") == "times":
		_interval_since = datetime.now()
	store.set("bot.check_update_mode", "interval")

def save_update_times(times):
	"""
	Stores the update times and puts them in force. With none left the checks
	go back to the interval: fixed times with nothing to go by would never
	check again.
	"""
	store.set("bot.check_update_times", sort_update_times(times))
	if times:
		store.set("bot.check_update_mode", "times")
	else:
		check_by_interval()

def add_update_time(cron):
	"""
	Adds a time to the ones kept and puts them all in force. Returns False,
	adding nothing, when there is no room for another.

	To the ones kept rather than to the ones in force: a button from an old
	message, pressed while the interval is chosen, must not cost the times
	kept for when fixed times are chosen again.
	"""
	times = kept_update_times()
	if cron not in times:
		if len(times) >= MAX_UPDATE_TIMES:
			return False
		times.append(cron)
	save_update_times(times)
	return True

def drop_update_time(cron):
	"""
	Takes a time off the ones kept. The last one going takes the checks back to
	the interval; otherwise the choice between the two stays as it was, so an
	old button pressed while the interval is chosen does not switch it.
	"""
	times = [kept for kept in kept_update_times() if kept != cron]
	store.set("bot.check_update_times", times)
	if not times:
		check_by_interval()

def daily_update_time(hour, minute=0):
	"""The cron of every day at `hour`:`minute`, as a typed time is kept."""
	return f"{minute} {hour} * * *"

def _time_of_day(cron):
	"""The (hour, minute) of a cron that is one time of every day, or None for any other."""
	fields = cron.split()
	if len(fields) == 5 and fields[2:] == ["*", "*", "*"] and fields[0].isdigit() and fields[1].isdigit():
		return int(fields[1]), int(fields[0])
	return None

def normalize_update_time(cron):
	"""
	A cron as it is kept: single spaces, and a time of every day written the
	one way the buttons write it. `00 04 * * *` typed by hand is 04:00, and
	kept as it was typed it was a second 04:00 the buttons did not know about.
	"""
	cron = " ".join(cron.split())
	daily = _time_of_day(cron)
	return daily_update_time(*daily) if daily else cron

def sort_update_times(times):
	"""The times of day first, in the order of the clock, and then the crons as they were added."""
	def order(cron):
		daily = _time_of_day(cron)
		return (0, *daily) if daily else (1,)
	return sorted(times, key=order)

def parse_update_time(raw):
	"""
	Reads a typed update time as the cron it is kept as, raising ValueError when
	it is not one.

	A time of day is what most people want, so 4, 4:00 and 04:30 mean every day
	at that time. Anything else has to be a cron.
	"""
	text = " ".join(str(raw).split())
	match = re.fullmatch(r"(\d{1,2})(?::(\d{2}))?", text)
	if match:
		hour, minute = int(match[1]), int(match[2] or 0)
		if hour > 23 or minute > 59:
			raise ValueError(f"not a time of day: {raw!r}")
		return daily_update_time(hour, minute)
	if not is_update_time(text):
		raise ValueError(f"not an update time: {raw!r}")
	return normalize_update_time(text)

def describe_update_time(cron):
	"""A daily time as 04:00, the way it was most likely typed; any other cron as it is."""
	daily = _time_of_day(cron)
	return f"{daily[0]:02d}:{daily[1]:02d}" if daily else cron

# How many update times a single line names before it counts the rest.
UPDATE_TIMES_IN_A_LINE = 3

def describe_update_times(times):
	"""
	The times for a line that has to stay a line, a button of /settings or the
	starting message: the first few, and how many more there are.
	"""
	named = ", ".join(describe_update_time(cron) for cron in times[:UPDATE_TIMES_IN_A_LINE])
	more = len(times) - UPDATE_TIMES_IN_A_LINE
	return f"{named} +{more}" if more > 0 else named

def next_update_time(times, after):
	"""The first moment after `after` that one of `times` comes round."""
	return min(croniter(cron, after).get_next(datetime) for cron in times)

# Since when the wait for the next check counts the interval. None while it does
# not: at fixed times, or with one going on.
_interval_since = None

def next_update_check():
	"""When the next update check is due, or None when that is not known."""
	now, times, since = datetime.now(), update_check_times(), _interval_since
	due = next_update_time(times, now) if times else since and since + timedelta(hours=update_interval_hours())
	return due if due and due > now else None

def wait_for_next_update_check(since=None):
	"""
	Waits until the next update check is due, in short steps.

	Due is once the configured interval has gone by or, at fixed times, once one
	of them has come round since the wait began. Both are read again on every
	step, so a change made from /settings, switching between the two included,
	applies during the current wait rather than after it. The wait also ends
	early when update checks are switched off.

	Fixed times set during the wait count from when they were set, and so does
	an interval chosen instead of them: from when the wait began, a time added
	at 10:00 that had gone by at 08:00, or the hours spent waiting for one,
	started a check there and then.

	`since` is when the pass before this wait began, for the fixed times to
	count from: one that came round while that pass was still running is due
	as soon as it ends, rather than skipped until its next day.
	"""
	global _interval_since
	since = since or datetime.now()
	waited = 0.0
	logged = None
	while True:
		_interval_since = None
		if not store.get("bot.check_updates"):
			return
		times = update_check_times()
		if times:
			if times != logged:
				if logged is not None:
					since = datetime.now()
				debug(f"Waiting for the next update check at {', '.join(times)}...")
				logged = times
			if next_update_time(times, since) <= datetime.now():
				return
			step = UPDATE_CHECK_POLL_SECONDS
		else:
			interval_hours = update_interval_hours()
			target = max(interval_hours * 3600, UPDATE_CHECK_POLL_SECONDS)
			if interval_hours != logged:
				if isinstance(logged, list):
					waited = 0.0
				debug(f"Waiting {interval_hours} hours for the next update check...")
				logged = interval_hours
			if waited >= target:
				return
			step = min(UPDATE_CHECK_POLL_SECONDS, target - waited)
			_interval_since = datetime.now() - timedelta(seconds=waited)
		time.sleep(step)
		waited += step


class DockerUpdateMonitor:
	def __init__(self):
		# What the pass found to update on its own, as (host_id, reference,
		# name, label): updated together once every host has been checked.
		# `label` is the DCB-* label that asked for it, or None when it was the
		# setting chosen from the bot. On the instance and emptied by every
		# pass: a list on the class would be one list for every monitor.
		self._auto_targets = []
		# How many containers the pass reached a decision on —checked, or left
		# out on purpose: stopped, ignored— and how many it failed to check.
		# A pass is the first done when it decided and nothing failed: with a
		# pull failing at boot, an ignored container alone does not make the
		# next pass announce every update there was before the install.
		self._decided = 0
		self._failed = 0

	def detectar_actualizaciones(self):
		# Whether the checks are only now beginning: on start, or switched back
		# on from /settings.
		resuming = True
		while True:
			if not store.get("bot.check_updates"):
				# The daemon runs even with checks disabled so that turning them
				# back on from /settings takes effect without a restart.
				time.sleep(UPDATE_CHECK_POLL_SECONDS)
				resuming = True
				continue

			# At fixed times, checks that are only now beginning wait for their
			# time too: checking on every start, or the moment they are switched
			# back on, would update at whatever hour that happened to be, which
			# is what choosing the times is for. Not on a fresh install, whose
			# first pass only fills the cache.
			if resuming:
				resuming = False
				if update_check_times() and store.update_check_done():
					wait_for_next_update_check()
					continue

			# The first pass on this install fills the cache quietly: anything
			# it finds is pre-existing rather than new, and announcing every
			# pending update at once is what used to happen after every
			# container recreation.
			# One bad pass must not end the checks for the life of the process:
			# anything that raises outside the per-host guard —listing the
			# hosts, sending the message, saving its state on a full disk—
			# used to kill this thread with nothing said, and updates were
			# never checked again until a restart.
			began = datetime.now()
			try:
				cold_cache = not store.update_check_done()
				if cold_cache:
					debug("Update cache is empty: this pass will fill it without notifying")
				self._check_fleet(cold_cache)
				# Only once it has decided on something. Waiting for the cache
				# to have an entry left an install whose containers were all
				# ignored, or stopped, cold for good: the first update found
				# after one came back was saved as announced without a word.
				if store.has_update_cache() or (self._decided and not self._failed):
					store.mark_update_check_done()
			except Exception as e:
				error(f"Update check pass failed, retrying at the next interval: [{e}]")
			wait_for_next_update_check(began)

	def _check_fleet(self, cold_cache):
		"""
		One pass over every host, ending in a single message for what it found.

		Kept out of the loop so a pass can be run on its own in a test: all the
		loop adds is the waiting, and the waiting is measured in hours.
		"""
		count_usage("auto_update_check")
		# Every reachable host, in the order they are configured. One being
		# down degrades its own check and nothing else.
		all_updates = []  # list of [reference, name] pairs, across every host
		anything_new = False
		self._auto_targets = []
		self._decided = 0
		self._failed = 0
		listed = hosts_with_containers()
		for entry, owner, containers in listed:
			try:
				# The cache written once for the host, not once per container.
				with store.batch("updates"):
					found, has_new = self._check_host(entry, owner, cold_cache, containers)
				all_updates.extend(found)
				anything_new = anything_new or has_new
			except Exception as e:
				self._failed += 1
				error(f"Update check failed on {entry.get('alias', entry['id'])}: [{e}]")
		try:
			forget_gone_container_settings(listed)
		except Exception as e:
			error(f"Could not tidy the per-container settings: [{e}]")

		# What updates on its own goes first, then the message with buttons for
		# the rest, so that one is left at the bottom of the chat and nothing
		# it invites runs alongside the batch. The bot goes last of all and on
		# its own: from there it is replaced by the new one, and anything after
		# it would never happen. Each step in a finally, because the one before
		# failing —a full disk saving the message— must not cost the next.
		own = [t for t in self._auto_targets if is_own_container(t[0], ref_id(t[1]), t[2])]
		others = [t for t in self._auto_targets if t not in own]
		try:
			self._auto_update(others)
		finally:
			try:
				self._announce(all_updates, anything_new)
			finally:
				self._auto_update(own)

	def _announce(self, all_updates, anything_new):
		"""The single fleet-wide message for what a pass found."""

		# One message for the whole fleet rather than one per host: with four
		# hosts that was four taps to update everything, and the list has
		# each container under its host when it spans machines.
		# The bot's own update keeps its dedicated message — updating it
		# recreates the bot mid-batch, which would leave the rest undone.
		#
		# A host only reports something new on a warm cache, so anything_new
		# carries the "the first pass announces nothing" rule with it.
		if not (all_updates and anything_new):
			return
		if is_muted():
			debug(f"Message [{get_text('available_updates', len(all_updates))}] kept until the mute ends")
			store.state_set("updates_unannounced", True)
			return
		send_update_list(all_updates)

	def _auto_update(self, targets):
		"""
		Updates what the pass found to update on its own, in a single batch.

		The batch /updateall runs when they are ticked by hand: one progress
		message and one summary for the whole pass, across hosts. Updated one
		by one as they were found, each was a batch of its own, and four
		containers on one machine left four messages.

		What was updated from somewhere else in the meantime, or removed, is
		left out without a word: the pass can take minutes, and a summary
		saying "already up to date" about something nobody asked for is noise.
		"""
		live = []
		for host_id, reference, name, label in targets:
			owner, container = find_live_container(reference, name)
			if container is None:
				debug(f"Auto-update of {name} skipped: it is gone since the check")
				continue
			# Asked again: a tap from "tell me" to "do not check" goes through
			# "update on its own", and the check may have passed by just then.
			if update_mode(owner.host_id, container.name, container.labels)[0] != "auto":
				debug(f"Auto-update of {name} skipped: it is no longer set to update on its own")
				continue
			reference = container_ref(owner.host_id, container)
			if runs_latest_image(reference, container.name):
				debug(f"Auto-update of {name} skipped: it already runs the newest image")
				continue
			debug(f"Auto-updating container {name}")
			count_usage("auto_label_update" if label else "auto_bot_update")
			live.append((owner.host_id, reference, container.name))
		if not live:
			return
		if store.get("bot.extended_messages"):
			# Step by step, as extended messages are asked for: each one said
			# right before its own update, not all of them up front.
			for host_id, reference, name in live:
				auto_update_send(f'{host_label(host_id)}{get_text("auto_update", name)}')
				update_containers([(reference, name)], send=auto_update_send, report_up_to_date=False)
			return
		update_containers([(reference, name) for _, reference, name in live],
						  send=auto_update_send, report_up_to_date=False)

	def _check_host(self, entry, owner, cold_cache, containers):
		"""
		Checks one host for updates, returning ([reference, name], has_new).

		What it finds feeds the single fleet-wide message _check_fleet sends,
		and what is to update on its own goes to self._auto_targets for the
		batch at the end of the pass. This sends nothing itself except the
		bot's own "update available" — kept apart on purpose, since updating it
		recreates the bot mid-batch.

		`containers` is what the sweep already listed for this host. Asking the
		daemon again here would be a second round trip for one answer, and
		sorting it again without naming the host would put another machine's
		container ahead of the bot's own whenever the two share a name.

		Hosts are checked one at a time, in sequence, rather than a thread each
		— unlike the listing that feeds this, which is parallel because nothing
		is downloaded to list. Here every host would be pulling images, and
		doing that at once saturates the same network and disk; with an
		interval measured in hours there is nothing to gain by it either.
		"""
		host_id = entry["id"]
		grouped_updates_containers = []  # list of [reference, name] pairs
		should_notify = False
		# One pull per image, not per container: five services on the same
		# image were five manifest requests, each one counted against Docker
		# Hub's anonymous rate limit. A failure is remembered too, so the rest
		# of that image's containers do not ask again in the same pass.
		pulled = {}
		for container in containers:
			if container.status in ("exited", "dead", "created") and not store.get("bot.check_update_stopped_containers"):
				debug(f"Ignoring update check for container {container.name} (stopped)")
				self._decided += 1
				continue

			mode, label = update_mode(host_id, container.name, container.labels)
			if mode == "ignore":
				debug(f"Ignoring update check for container {container.name} ({'label' if label else 'setting'})")
				self._decided += 1
				continue

			# Listed, not inspected: the platform the pull has to ask for is
			# only in the inspect (ImageManifestDescriptor), so it is fetched
			# here, after the containers skipped above that the list could
			# answer for.
			#
			# A container gone since the listing —removed, or recreated under a
			# new id from outside the bot— is skipped. Failing here, outside
			# the try below, threw away every update already found on the host,
			# and those were saved as announced without ever being announced.
			try:
				if getattr(container, "listed", False):
					container.reload()
				image_with_tag = container.attrs['Config']['Image']
			except docker.errors.NotFound:
				debug(f"Update check: {container.name} is gone since it was listed, skipped")
				continue
			versions = None
			try:
				# One pull per image and platform: two containers on the same
				# tag may run different architectures of it.
				has_update, versions = registry_update(owner.client, host_id, container, image_with_tag, pulled)
				if has_update:
					# One that might be the bot is announced instead: it would be
					# turned down, and told so, at every pass. Not when it is
					# known by its name: that one updates itself.
					if mode == "auto" and (is_own_container(host_id, container.id, container.name) or not might_be_the_bot(host_id, image_with_tag)):
						# Not here: all together at the end of the pass, in one
						# batch. The bot among them, which updating would
						# recreate halfway through, with the hosts after this one
						# unchecked.
						debug(f"{container.name} update detected! Updated at the end of the pass")
						self._auto_targets.append((host_id, container_ref(host_id, container), container.name, label))
						# Pending until it goes through, which is what clears it:
						# one that failed was in no list, to try by hand.
						save_container_update_status(image_with_tag, container.name, has_update, host_id, versions)
						self._decided += 1
						continue
					old_has_update = read_container_update_status(image_with_tag, container.name, host_id)
					if not is_own_container(host_id, container.id, container.name):
						grouped_updates_containers.append([container_ref(host_id, container), container.name])

					if old_has_update is True:
						debug("Update already notified")
						# Not announced again, but a newer release than the one
						# announced is what the update will now bring, and what
						# every later message about it has to say.
						if store.update_versions(host_id, container.name) != versions:
							save_container_update_status(image_with_tag, container.name, has_update, host_id, versions)
						continue

					if is_own_container(host_id, container.id, container.name):
						if cold_cache:
							debug(f"The update of {container.name} is not announced: first pass")
						elif is_muted():
							debug(f"The update of {container.name} is kept until the mute ends")
							store.state_set("updates_unannounced", True)
						else:
							announce_own_update(container_ref(host_id, container), container.name, versions)
						# Persist the "already notified" status so the bot is not spammed
						# every cycle. Other containers reach the equivalent save below
						# via the grouped-updates flow; the bot's self-update has its
						# own dedicated message and would otherwise skip it.
						save_container_update_status(image_with_tag, container.name, has_update, host_id, versions)
						continue

					should_notify = not cold_cache
			except Exception as e:
				# What was known stays as it was. Forgetting it on a failed pull
				# —a Docker Hub rate limit, a registry down for the night— made
				# the next pass that worked take an update it had already
				# announced for a new one, and announce it again.
				# Named, because the error alone —a registry that does not
				# resolve, say— does not always say which container it was.
				error(f"Could not check update for {container.name} ({image_with_tag}) "
					  f"on {host_registry.alias(host_id)}: [{e}]")
				self._failed += 1
				continue
			save_container_update_status(image_with_tag, container.name, has_update, host_id, versions)
			self._decided += 1

		return grouped_updates_containers, should_notify


	def demonio_update(self):
		"""Start update daemon with limited retries to prevent infinite restart loops."""
		max_retries = 5
		retry_count = 0

		while retry_count < max_retries:
			try:
				thread = threading.Thread(target=self.detectar_actualizaciones, daemon=True)
				thread.start()
				return  # Successfully started
			except Exception as e:
				retry_count += 1
				if retry_count >= max_retries:
					error(f"Update daemon failed {max_retries} times. Stopping. Last error: [{e}]")
					return
				error(f"Update daemon error (attempt {retry_count}/{max_retries}). Retrying in 5 seconds... Error: [{e}]")
				time.sleep(5)

# --- AJUSTES (/settings) -----------------------------------------------------
#
# Booleans the menu can flip directly. Whitelisted rather than taken from the
# callback data as-is, so a crafted callback cannot write arbitrary keys into
# the settings file.
SETTINGS_TOGGLES = {
	"check_updates": "button_settings_check_updates",
	"check_update_stopped_containers": "button_settings_check_stopped",
	"extended_messages": "button_settings_extended_messages",
	"multi_selection": "button_settings_multi_selection",
	"telemetry": "button_settings_telemetry",
}

# Which screen each toggle belongs to, so pressing one repaints the screen it
# was pressed on instead of bouncing back to the top level.
SETTINGS_TOGGLE_SCREEN = {
	"extended_messages": "main",
	"multi_selection": "main",
	"check_updates": "updates",
	"check_update_stopped_containers": "updates",
	"telemetry": "telemetry",
}

# --- ESTADÍSTICAS ANÓNIMAS ---------------------------------------------------
#
# Once a day, a snapshot of the settings and how many times each command and
# button was used, sent to telemetry.dgongut.com. Numbers, yes/no and values
# from closed lists only: never a name, an id or an address. What may be sent
# is declared in the manifest of the telemetry repo, which also drops anything
# that is not declared, and is listed on the project's privacy page.
#
# On by default, with no notice asking first. Nothing is counted or sent
# unless both hold:
#
#	allowed    the storage is a volume, and TELEMETRY=0 is not set
#	on         the setting, flipped from /settings
#
# Without a volume the install id would be new on every recreate, so one
# installation would count as many, and turning it off would not survive the
# next update.

TELEMETRY_PROJECT = "docker-controller-bot"
# Shown instead of the whole list when the preview would not fit a message.
TELEMETRY_PREVIEW_USAGE_KEYS = 25

def telemetry_forced_off():
	"""
	Why telemetry is off whatever the setting says, or None when it is not.

	Returns the variable that turned it off, or "volume" when the storage
	would not survive a recreate.
	"""
	if telemetry.disabled_by_environment():
		return "TELEMETRY"
	if not store.is_persistent():
		return "volume"
	return None

def telemetry_on():
	"""Whether the setting is on and nothing overrides it."""
	return telemetry_forced_off() is None and bool(store.get("bot.telemetry"))

def _containers_bucket(count):
	"""A container count as the range the manifest declares, never the number."""
	for limit, label in ((0, "0"), (5, "1-5"), (10, "6-10"), (25, "11-25"), (50, "26-50"), (100, "51-100")):
		if count <= limit:
			return label
	return "101+"

def collect_telemetry_metrics():
	"""
	The snapshot sent with each ping, on the telemetry thread.

	Every key here has to be declared in the manifest, or the server drops it.
	Counting containers is the slow part and the one that can fail: a host
	that does not answer is simply left out, and without any host the key is
	left out rather than sent as zero.
	"""
	configured = host_registry.hosts(include_paused=True)
	schemes = [str(entry.get("url", "")).split("://", 1)[0].lower() for entry in configured]
	at_fixed_times = bool(update_check_times())
	metrics = {
		"hosts": len(configured),
		"hosts_paused": sum(1 for entry in configured if entry.get("paused")),
		"hosts_ssh": schemes.count("ssh"),
		"hosts_tcp": schemes.count("tcp"),
		"schedules": sum(1 for task in schedule_manager.all() if task["enabled"]),
		"admins": len(ADMIN_IDS),
		# The environment and not the global: that one falls back to the admin
		# when there is no group, which would make everyone look like a group.
		"telegram_group": bool(os.environ.get("TELEGRAM_GROUP")),
		"language": language(),
		"button_columns": button_columns(),
		"check_updates": bool(store.get("bot.check_updates")),
		"check_update_stopped_containers": bool(store.get("bot.check_update_stopped_containers")),
		"extended_messages": bool(store.get("bot.extended_messages")),
		"multi_selection": bool(store.get("bot.multi_selection")),
		"notification_channel": notification_channel() is not None,
		"legacy_volume": store.uses_legacy_root(),
	}
	# Which of the two the checks go by, and the interval only when it is the
	# interval: at fixed times it is a number kept from before that nothing
	# uses, and sent it would count as somebody checking every so many hours.
	# Never the times themselves.
	metrics["check_update_mode"] = "times" if at_fixed_times else "interval"
	if not at_fixed_times:
		metrics["check_update_every_hours"] = update_interval_hours()

	try:
		listed = hosts_with_containers()
		if listed:
			total = auto_update = ignore_updates = auto_update_bot = ignore_updates_bot = 0
			for entry, _owner, containers in listed:
				for container in containers:
					labels = container.labels or {}
					total += 1
					auto_update += label_enabled(labels, LABEL_AUTO_UPDATE)
					ignore_updates += label_enabled(labels, LABEL_IGNORE_CHECK_UPDATES)
					# Apart from the labels, rather than counted with them:
					# those two are declared as what carries the label, and
					# their history says so.
					mode, label = update_mode(entry["id"], container.name, labels)
					if label is None:
						auto_update_bot += mode == "auto"
						ignore_updates_bot += mode == "ignore"
			metrics["containers"] = _containers_bucket(total)
			metrics["containers_auto_update"] = auto_update
			metrics["containers_ignore_updates"] = ignore_updates
			metrics["containers_auto_update_bot"] = auto_update_bot
			metrics["containers_ignore_updates_bot"] = ignore_updates_bot
	except Exception as e:
		debug(f"Telemetry could not count containers: {e}")

	try:
		docker_version = str(host_registry.client(host_registry.local_host_id()).version().get("Version", ""))
		metrics["docker_major"] = int(docker_version.split(".", 1)[0])
	except Exception as e:
		debug(f"Telemetry could not read the Docker version: {e}")
	return metrics

telemetry_client = telemetry.Telemetry(
	project=TELEMETRY_PROJECT,
	version=VERSION,
	state_path=os.path.join(store.state_dir(), "telemetry.json"),
	metrics=collect_telemetry_metrics,
	enabled=telemetry_on,
	endpoint=TELEMETRY_ENDPOINT,
	log=debug,
	debug=TELEMETRY_DEBUG,
)
if TELEMETRY_DEBUG:
	warning(f"TELEMETRY_DEBUG is on: statistics go to {TELEMETRY_ENDPOINT} a minute after every start")

def count_usage(key):
	"""Counts one use of `key` for today's ping. Never raises into the caller."""
	try:
		telemetry_client.count(key)
	except Exception as e:
		debug(f"Telemetry could not count {key}: {e}")

def disable_telemetry():
	"""
	Turns telemetry off and forgets this installation.

	The id goes with it, so turning it back on later starts as a new
	installation rather than stitching the two periods together.
	"""
	store.set("bot.telemetry", False)
	telemetry_client.forget()

def build_telemetry_preview():
	"""
	Exactly what the next ping would carry, as a message.

	The usage counters are cut to the most used ones when the whole list
	would not fit in a Telegram message, and the message says so.
	"""
	payload = telemetry_client.preview()
	usage = payload.get("usage") or {}
	hidden = 0
	if len(usage) > TELEMETRY_PREVIEW_USAGE_KEYS:
		ranked = sorted(usage.items(), key=lambda item: (-item[1], item[0]))
		payload["usage"] = dict(ranked[:TELEMETRY_PREVIEW_USAGE_KEYS])
		hidden = len(usage) - TELEMETRY_PREVIEW_USAGE_KEYS
	body = html.escape(json.dumps(payload, indent=1, ensure_ascii=False, sort_keys=True))
	text = f'{get_text("telemetry_preview")}\n\n<pre>{body}</pre>'
	if hidden:
		text += f'\n{get_text("telemetry_preview_truncated", hidden)}'
	return text, _add_navigation(InlineKeyboardMarkup(), "settingsTelemetry")

def build_settings_telemetry():
	"""
	The statistics screen: what they are, the switch, and what they send.

	When something outside the menu has turned them off there is no switch,
	only the reason, because pressing it would change nothing.
	"""
	forced = telemetry_forced_off()
	lines = [get_text("settings_telemetry_title"), "", get_text("settings_telemetry_help")]
	markup = InlineKeyboardMarkup(row_width=1)
	if forced == "volume":
		lines += ["", get_text("settings_telemetry_forced_volume")]
	elif forced:
		lines += ["", get_text("settings_telemetry_forced_env", forced)]
	else:
		markup.add(_toggle_button("telemetry"))
	markup.add(InlineKeyboardButton(get_text("button_telemetry_show"), callback_data="telemetryShow"))
	_add_navigation(markup, "settings")
	return "\n".join(lines), markup

def _format_interval(hours):
	"""Shows 4.0 as 4 and leaves 0.5 alone, so the menu reads like a number."""
	try:
		hours = as_interval_hours(hours)
	except (TypeError, ValueError):
		return "4"
	return str(int(hours)) if hours == int(hours) else str(hours)

def _toggle_button(field):
	"""A toggle row: green when it is on, red when it is off."""
	return buttons.state_button(get_text(SETTINGS_TOGGLES[field]), store.get(f"bot.{field}"), f"settingsToggle|{field}")

def _add_navigation(markup, back_callback):
	"""
	The last row of a menu screen: one step back, and out.

	Both, always, and through the same function: a screen with only a way back
	leaves the menu open with no way to dismiss it, and one with only a close
	button makes going up a level mean starting over from /start. Sharing a row
	keeps the two apart from the options above them.
	"""
	markup.row(
		InlineKeyboardButton(get_text("button_back"), callback_data=back_callback),
		InlineKeyboardButton(get_text("button_close"), callback_data="cerrar"))
	return markup

def build_settings():
	"""
	Renders the settings menu.

	Every value lives on its own button rather than in a block of text above
	them: repeating each setting in both places meant reading the same thing
	twice and left the buttons unable to say what they were currently set to.
	The rows are ordered so the three update settings sit together, which is
	what gives "check stopped ones too" something to be about.

	One row per setting, because a label carrying its value is too long to
	share a line without Telegram truncating it.
	"""
	locale_code = language().upper()
	channel = notification_channel()

	markup = InlineKeyboardMarkup(row_width=1)
	markup.add(InlineKeyboardButton(
		get_text("settings_row_language", LANGUAGE_NAMES.get(locale_code, locale_code)),
		callback_data="settingsLanguage"))
	markup.add(InlineKeyboardButton(
		get_text("settings_row_columns", button_columns()),
		callback_data="settingsColumns"))
	markup.add(_toggle_button("extended_messages"))
	markup.add(_toggle_button("multi_selection"))
	markup.add(buttons.state_button(
		update_schedule_text("settings_row_updates_on", "settings_row_updates_at")
		if store.get("bot.check_updates") else get_text("settings_row_updates_off"),
		store.get("bot.check_updates"), "settingsUpdates"))
	markup.add(InlineKeyboardButton(get_text("settings_row_notifications"), callback_data="settingsNotifications"))
	markup.add(InlineKeyboardButton(
		get_text("settings_row_channel", channel or get_text("settings_not_set")),
		callback_data="settingsAskChannel"))
	markup.add(InlineKeyboardButton(
		# Todos, pausados incluidos: la fila dice cuántas máquinas tienes
		# configuradas, no cuántas están respondiendo ahora mismo.
		get_text("settings_row_hosts", len(host_registry.hosts(include_paused=True))),
		callback_data="settingsHosts"))
	if channel:
		markup.add(InlineKeyboardButton(get_text("button_settings_clear_channel"), callback_data="settingsClearChannel", style=buttons.RED))
	markup.add(buttons.state_button(get_text("settings_row_telemetry"), telemetry_on(), "settingsTelemetry"))
	_add_navigation(markup, "startMenu")

	# Nothing but the title: every value is on a button, and the file location
	# is answered by the README rather than by a line nobody needs twice a year.
	# The persistence warning stays, because that one is a problem to act on.
	lines = [get_text("settings_title")]
	if not store.is_persistent():
		lines.append("")
		lines.append(get_text("settings_not_persistent"))

	return "\n".join(lines), markup

def build_settings_updates(opened=None):
	"""
	The update-checking settings: whether, when and what, on one screen.

	They get their own screen because "include the stopped containers" cannot
	explain itself in a label: it needs both "in the update check" and "which
	containers", and no name short enough to be a button carries all of that.
	Here each part has its title, and its rows are unambiguously about that.

	When is one choice between two, every so many hours or at fixed times, and
	each is a part that unfolds to what it goes by: picking there is choosing
	it. They were three screens, to end up tapping "12 h". The one in force is
	unfolded, and the one just changed, which is `opened`: "interval" or "times".
	"""
	text = [get_text("settings_updates_title"), get_text("settings_updates_help"), buttons.row([_toggle_button("check_updates")])]
	if store.get("bot.check_updates"):
		times, due = update_check_times(), next_update_check()
		shown = {"times" if times else "interval", opened}
		text += [get_text("settings_when_title"), get_text("settings_when_help")]
		if times:
			text.append(get_text("settings_when_times", _update_times_listed(times)))
		if due:
			text.append(get_text("settings_when_next", day_and_time(due)))
		text += [folded(get_text("button_settings_update_every", _format_interval(update_interval_hours())), _interval_choices(), opened="interval" in shown),
					folded(get_text("button_settings_update_at_times"), _time_choices(), opened="times" in shown)]
	text += [get_text("settings_what_title"), buttons.row([_toggle_button("check_update_stopped_containers")]),
				buttons.row([InlineKeyboardButton(get_text("settings_row_containers"), callback_data="settingsContainers")]), "<hr/>"]
	return "\n".join(text), _add_navigation(InlineKeyboardMarkup(row_width=1), "settings")

def update_schedule_text(every_key, at_key):
	"""
	When the checks run, through whichever of the two texts fits: `every_key`
	with the interval, or `at_key` with the fixed times.
	"""
	times = update_check_times()
	if times:
		return get_text(at_key, describe_update_times(times))
	return get_text(every_key, _format_interval(update_interval_hours()))

def _update_times_listed(times):
	"""Every time, for the text of a screen: a cron has commas of its own, so they are not what separates them."""
	return " · ".join(html.escape(describe_update_time(cron)) for cron in times)

# The intervals offered as buttons, in hours. Any other is typed.
UPDATE_INTERVAL_CHOICES = (1, 2, 4, 6, 12, 24)

def _interval_choices():
	"""
	The usual intervals as buttons, with the one in force marked, and a button
	to type any other: decimals, or a number that is not among them. The one
	set is among them even so, to go back to it from the fixed times.
	"""
	current, in_force = update_interval_hours(), not update_check_times()
	return "\n".join((buttons.rows([
		buttons.choice_button(get_text("button_settings_update_interval_value", _format_interval(hours)), in_force and hours == current,
							"settingsUpdateEvery" if hours == current else f"settingsUpdateIntervalSet|{hours}")
		for hours in sorted({*UPDATE_INTERVAL_CHOICES, current})], 3),
		buttons.row([InlineKeyboardButton(get_text("button_settings_update_interval_type"), callback_data="settingsAskInterval")])))

def choose_update_interval(chat_id, message_id):
	"""Switches the checks to every so many hours, the ones already set."""
	check_by_interval()
	render_settings(chat_id, message_id, "updates", opens=False)

def set_update_interval(chat_id, message_id, hours):
	"""Sets the interval to one picked from the buttons, which is choosing it too."""
	try:
		hours = int(hours)
	except (TypeError, ValueError):
		hours = None
	if hours not in UPDATE_INTERVAL_CHOICES:
		warning(f"Ignored invalid update interval: {hours}")
	else:
		store.set("bot.check_update_every_hours", float(hours))
		check_by_interval()
	render_settings(chat_id, message_id, "updates", opens=False)

def _time_choices():
	"""
	The hours of the day as buttons, for the times most people want: one tap
	adds an hour and another takes it away. Anything finer, a time with minutes
	or a cron, is typed from the button below them, and has a button of its own
	to take it away, since none of the hours stands for it.

	While the interval is the one in force none is marked, and the times kept
	from before are a button to go back to them, which picking another does too.
	"""
	times, kept = update_check_times(), kept_update_times()
	on_the_hour = {daily_update_time(hour): hour for hour in range(24)}
	rows = [get_text("settings_pick_time_help")]
	if kept and not times:
		rows.append(buttons.row([InlineKeyboardButton(f"↩️ {describe_update_times(kept)}", callback_data="settingsUpdateAtTimes")]))
	rows.append(buttons.rows([buttons.choice_button(f"{hour:02d}:00", cron in times, f"settingsUpdateTimeToggle|{hour}")
								for cron, hour in on_the_hour.items()], 4))
	rows += [buttons.row([InlineKeyboardButton(get_text("button_settings_update_time_remove", describe_update_time(cron)),
							callback_data=f"settingsUpdateTimeRemove|{cron}", style=buttons.RED)]) for cron in times if cron not in on_the_hour]
	rows.append(buttons.row([InlineKeyboardButton(get_text("button_settings_update_time_type"), callback_data="settingsUpdateTimeType")]))
	return "\n".join(rows)

def ask_update_time(user_id):
	"""Asks for a time to type, coming back to the times once it is answered."""
	ask_text_input(user_id, "check_update_time", "settings_ask_update_time", back_to="updates:times")

def choose_update_times(chat_id, message_id):
	"""
	Switches the checks to fixed times, the ones kept from an earlier time if
	there are any. With none, it shows the hours to pick the first from, since
	fixed times with nothing to go by is no choice.
	"""
	if kept_update_times():
		store.set("bot.check_update_mode", "times")
	render_settings(chat_id, message_id, "updates:times", opens=False)

def toggle_update_hour(call_id, chat_id, message_id, hour):
	"""
	Adds an hour picked from the buttons, or takes it away if it was there.
	With no room for another, an alert says so and nothing changes.
	"""
	try:
		cron = daily_update_time(int(hour))
	except (TypeError, ValueError):
		cron = None
	if not is_update_time(cron):
		warning(f"Ignored invalid update hour: {hour}")
		answer_callback_quietly(call_id)
		return
	if cron in update_check_times():
		drop_update_time(cron)
	elif not add_update_time(cron):
		answer_callback_quietly(call_id, text=alert_text(get_text("settings_update_times_full", MAX_UPDATE_TIMES)), show_alert=True)
		return
	answer_callback_quietly(call_id)
	render_settings(chat_id, message_id, "updates:times", opens=False)

def remove_update_time(chat_id, message_id, cron):
	"""
	Takes one time off the list, which stays unfolded. With none left it is the
	interval that is in force.
	"""
	drop_update_time(cron)
	render_settings(chat_id, message_id, "updates:times", opens=False)

def _checks_off_warning():
	"""What a per-container choice needs said while the checks are off."""
	return "" if store.get("bot.check_updates") else f'\n\n{get_text("settings_containers_checks_off")}'

# What a tap on a container moves it to: tell me, update on its own, do not
# check, and round again. "Update on its own" first, because it is what most
# taps are for. On the way to "do not check" it spends a moment there, which
# _auto_update covers: it asks again before updating anything.
NEXT_UPDATE_MODE = {None: "auto", "auto": "ignore", "ignore": None}

# And for notifications: everything, only problems, nothing, and round again.
NEXT_NOTIFICATION_LEVEL = {None: "problems", "problems": "none", "none": None}

def next_update_mode(host_id, mode, image):
	"""
	The mode a tap moves a container on to: the next one round, past "update
	on its own" for what might be the bot, which would only be refused —and
	every tap would then propose it again, with "do not check" out of reach.
	"""
	following = NEXT_UPDATE_MODE[mode]
	if following == "auto" and might_be_the_bot(host_id, image):
		following = NEXT_UPDATE_MODE[following]
	return following

# How each mode shows in front of a container's name in the list: the same
# as on the /info button.
UPDATE_MODE_ICONS = {None: "🔔", "auto": "🔄", "ignore": "🚫"}

# A per-container list is about one of two things, and its data says which:
# what the update check does with each container, or which of its events
# are announced. Everything else about the list is the same.
CONTAINER_LIST_KINDS = ("updates", "notifications")

def _list_kind(data):
	"""The kind of a list's data. One saved before there were two is of updates."""
	kind = data.get("kind") if isinstance(data, dict) else None
	return kind if kind in CONTAINER_LIST_KINDS else "updates"

def _values_explained(texts, styles):
	"""What each color of a per-container list stands for, with the words of the /info button."""
	dots = {buttons.GREEN: "🟢", buttons.BLUE: "🔵", buttons.RED: "🔴"}
	return bullets(f"{dots[style]} {get_text(texts[value])}" for value, style in styles.items())

def _settings_containers_header(kind="updates"):
	if kind == "notifications":
		return "\n".join((get_text("settings_notifications_title"), get_text("settings_notifications_help"),
							_values_explained(NOTIFICATION_LEVEL_BUTTONS, NOTIFICATION_LEVEL_STYLES),
							footer(get_text("settings_notifications_more"))))
	return "\n".join((get_text("settings_containers_title"), get_text("settings_containers_help"),
						_values_explained(UPDATE_MODE_BUTTONS, UPDATE_MODE_STYLES), footer(get_text("settings_containers_more"))))

def _container_list_back(kind, several_hosts):
	"""Where Back goes from a list: its hosts when there was a choice, else its screen."""
	if several_hosts:
		return "settingsNotifications" if kind == "notifications" else "settingsContainers"
	return "settings" if kind == "notifications" else "settingsUpdates"

def _list_extra(kind):
	"""What a list of updates says while the checks are off; nothing for the others."""
	return _checks_off_warning() if kind == "updates" else ""

def _away_lines(answered):
	"""
	The hosts that did not answer, or are paused, and have settings kept:
	they have no list to show, and what they have stays until they are back,
	or removed.
	"""
	stored = store.container_settings()
	return [get_text("settings_containers_host_away", host_alias(entry["id"]), len(stored[entry["id"]]))
			for entry in host_registry.hosts(include_paused=True)
			if entry["id"] not in answered and stored.get(entry["id"])]

def build_settings_containers_hosts(sections, answered, kind="updates"):
	"""
	Which host's containers to list, when more than one has any.

	A list per host rather than one for the fleet: across machines every
	button has to carry the host's name, one to a row, and sixty containers
	are sixty rows. `sections` are the hosts with containers to list, and
	`answered` the ids of every host that answered, with them or without.
	"""
	markup = InlineKeyboardMarkup(row_width=1)
	for entry, _owner, _containers in sections:
		markup.add(InlineKeyboardButton(f'🖥️ {entry.get("alias", entry["id"])}',
										callback_data=f'ctrHost|{kind}|{entry["id"]}'))
	_add_navigation(markup, _container_list_back(kind, False))

	lines = [_settings_containers_header(kind), "",
			 get_text("settings_containers_pick_host") if sections else get_text("error_no_containers_available")]
	lines += _away_lines(answered)
	return "\n".join(lines) + _list_extra(kind), markup

def container_list_items(containers):
	"""
	A host's containers as a per-container list keeps them: name, its DCB-*
	labels and its image, which is all a tap needs to know without asking
	the daemon again.
	"""
	def dcb_labels(labels):
		labels = labels if isinstance(labels, dict) else {}
		return {key: value for key, value in labels.items()
				if key in (LABEL_AUTO_UPDATE, LABEL_IGNORE_CHECK_UPDATES, LABEL_NOTIFICATIONS)}
	return [[container.name, dcb_labels(container.labels), container_image(container)]
			for container in containers]

def _container_list_key(chat_id, message_id):
	return f"ctr_list_{chat_id}_{message_id}"

def save_container_list(chat_id, message_id, data):
	write_cache_item(_container_list_key(chat_id, message_id), data)

def load_container_list(chat_id, message_id, host_id):
	"""
	A per-container list's data, or None when the button pressed is not from
	the list the message shows: expired, or left for another host by a tap
	or an admin quicker than this one. Its buttons carry the host for that.
	"""
	data = read_cache_item(_container_list_key(chat_id, message_id))
	if not isinstance(data, dict) or not isinstance(data.get("items"), list) or data.get("host") != host_id:
		return None
	return data

def clear_container_list(chat_id, message_id):
	delete_cache_item(_container_list_key(chat_id, message_id))

# Serialises what reads a per-container list and writes it back: a tap that
# waited on the daemon must not save over a Back or a page change made
# meanwhile, nor they over it.
container_list_lock = threading.Lock()

# How each notification level shows in front of a container's name.
NOTIFICATION_LEVEL_ICONS = {None: "🔔", "problems": "⚠️", "none": "🔕"}

# And its color, from the most to the least. Telegram has no yellow: the one
# in the middle is blue.
UPDATE_MODE_STYLES = {"auto": buttons.GREEN, None: buttons.BLUE, "ignore": buttons.RED}
NOTIFICATION_LEVEL_STYLES = {None: buttons.GREEN, "problems": buttons.BLUE, "none": buttons.RED}

def container_list_icon(current, label, icons=UPDATE_MODE_ICONS):
	"""How a container shows in the list: its value's icon, and 🏷️ in front when a label decides."""
	if not label:
		return icons[current]
	return "🏷️" if current is None else f"🏷️{icons[current]}"

def _list_entry(kind, host_id, name, labels, image):
	"""A container's value in a list, what decided it, the button's text and its code."""
	if kind == "notifications":
		current, label = notification_level(host_id, name, labels)
		return (current, label, container_list_icon(current, label, NOTIFICATION_LEVEL_ICONS),
				notification_level_code(NEXT_NOTIFICATION_LEVEL[current]))
	current, label = update_mode(host_id, name, labels)
	return (current, label, container_list_icon(current, label),
			update_mode_code(next_update_mode(host_id, current, image)))

def container_list_codes(data):
	"""What the buttons of a list may carry, by code."""
	return NOTIFICATION_LEVEL_CODES if _list_kind(data) == "notifications" else UPDATE_MODE_CODES

def build_settings_containers_list(data):
	"""
	One host's containers, each a tap away from the next mode.

	One list for the three rather than one per mode: each button says how
	its container is set, and a tap moves it on. The buttons carry the host,
	the container's place in the list and the mode the tap sets, never
	"next": two taps, or two admins on the same list, then land on the same
	answer instead of going round twice, and a tap on a list the message no
	longer shows lands on nothing.

	Saved on the spot, like the rest of /settings: /updateall asks to confirm
	because updating is costly, and choosing is not.
	"""
	host_id = data["host"]
	kind = _list_kind(data)
	items = data["items"]
	page, pages = update_keyboard_page(items, data.get("page", 0))
	start = page * UPDATE_KEYBOARD_PAGE_SIZE

	markup = InlineKeyboardMarkup(row_width=button_columns())
	shown = []
	for index in range(start, min(start + UPDATE_KEYBOARD_PAGE_SIZE, len(items))):
		name, labels, image = items[index]
		current, _label, icon, code = _list_entry(kind, host_id, name, labels, image)
		styles = NOTIFICATION_LEVEL_STYLES if kind == "notifications" else UPDATE_MODE_STYLES
		shown.append(InlineKeyboardButton(f"{icon} {name}", callback_data=f"ctrToggle|{host_id}|{index}|{code}", style=styles[current]))
	markup.add(*shown)
	if pages > 1:
		markup.row(*buttons.page_row(page, pages, lambda to: f"ctrPage|{host_id}|{to}"))
	# Back to the hosts when there was a choice of them.
	_add_navigation(markup, _container_list_back(kind, data.get("several_hosts")))

	lines = [host_label(host_id) + _settings_containers_header(kind)]
	if not items:
		lines += ["", get_text("error_no_containers_available")]
	if data.get("answered") is not None:
		away = _away_lines(data["answered"])
		if away:
			lines += [""] + away
	return "\n".join(lines) + _list_extra(kind), markup

def show_settings_containers(chat_id, message_id, kind="updates"):
	"""
	The hosts to choose from, or straight to the list when only one has
	containers to show — as the /info picker does.
	"""
	sections = hosts_with_containers()
	answered = [entry["id"] for entry, _owner, _containers in sections]
	sections = [section for section in sections if section[2]]
	if superseded(chat_id, message_id):
		return
	if len(sections) == 1:
		entry, _owner, containers = sections[0]
		show_settings_containers_list(chat_id, message_id, entry["id"], containers,
									  several_hosts=False, answered=answered, kind=kind)
		return
	text, markup = build_settings_containers_hosts(sections, answered, kind)
	edit_message_text(text, chat_id, message_id, reply_markup=markup, opens=True)

def show_settings_containers_list(chat_id, message_id, host_id, containers=None, several_hosts=True, answered=None,
								  kind="updates"):
	"""
	Lists one host's containers, in place of the menu.

	`answered` is given when there was no choice of host to make, and so no
	screen that named the hosts not answering: the list names them instead.
	"""
	if containers is None:
		try:
			containers = manager(host_id).list_containers()
		except Exception as e:
			leave_message(message_id, chat_id)
			host_is_silent(host_id, e.reason if isinstance(e, host_registry.HostUnavailable) else e)
			return
	if superseded(chat_id, message_id):
		return
	data = {"host": host_id, "kind": kind, "page": 0, "several_hosts": several_hosts,
			"answered": answered, "items": container_list_items(containers)}
	save_container_list(chat_id, message_id, data)
	text, markup = build_settings_containers_list(data)
	edit_message_text(text, chat_id, message_id, reply_markup=markup, opens=True)

def toggle_in_container_list(data, index, mode):
	"""
	Sets the container at `index` of a list to `mode`, the one its button
	said a tap would set.

	The container is looked at again first, one request: the list may have
	been open a while. Removed since —from the bot, or with docker rm—, a
	tap stored a setting for nothing, and its cleanup announced a month
	later; recreated with a label since, it stored a value the label then
	overrode, while the button said otherwise. The item is refreshed with
	what was found, so the repaint shows it.

	Returns None, or what to say in an alert when it was not done.
	"""
	name = data["items"][index][0]
	host_id = data["host"]
	try:
		live = manager(host_id).container_named(name)
	except Exception as e:
		reason = e.reason if isinstance(e, host_registry.HostUnavailable) else e
		return alert_text(host_unusable(host_id, reason))
	if live is None:
		return alert_text(get_text("container_does_not_exist", html.escape(name)))
	data["items"][index] = container_list_items([live])[0]
	_name, labels, image = data["items"][index]
	kind = _list_kind(data)
	current, label, _icon, _code = _list_entry(kind, host_id, name, labels, image)
	if label:
		return get_text("container_updates_by_label", label)
	if current == mode:
		return None
	if kind == "notifications":
		return set_notification_level(host_id, name, labels, mode)
	return set_update_mode(host_id, name, labels, image, mode)

def alert_text(text):
	"""A message's text for an alert, which is plain: its tags taken out."""
	return html.unescape(re.sub(r"<[^>]+>", "", text))

def expire_container_list(call_id):
	"""
	Says a per-container list can no longer be used.

	Without taking the buttons away, unlike an update list: the message may
	already show another screen, and a removal queued behind its repaint
	would leave that one without buttons.
	"""
	answer_callback_quietly(call_id, text=get_text("settings_containers_expired"), show_alert=True)

def build_settings_hosts():
	"""
	The list of Docker hosts, each with whether it answers right now and how
	many containers it has.

	Every host is checked in parallel with a deadline, so opening this with a
	machine unplugged costs a few seconds once instead of hanging for the sum
	of every timeout.

	Paused ones are listed too — this is the screen they are resumed from —
	but nobody asks them anything: a pause is precisely the answer to a machine
	that does not answer, so probing it here would bring back the wait it was
	meant to end.
	"""
	configured = host_registry.hosts(include_paused=True)
	totals = containers_by_host()
	markup = InlineKeyboardMarkup(row_width=1)
	for entry in configured:
		alias, screen = entry.get("alias", entry["id"]), f'settingsHost|{entry["id"]}'
		if entry.get("paused"):
			markup.add(InlineKeyboardButton(f"⏸️ {alias}", callback_data=screen))
		else:
			markup.add(buttons.state_button(f"🖥️ {alias}", entry["id"] in totals, screen))
	markup.add(InlineKeyboardButton(get_text("button_host_add"), callback_data="settingsHostAdd"))
	_add_navigation(markup, "settings")

	text = f'{get_text("settings_hosts_title")}\n{hosts_table(configured, totals)}\n{get_text("settings_hosts_help")}'
	return text, markup


def build_settings_host(host_id):
	"""
	One host: where it is, whether it answers, and what can be done to it.

	A screen of its own rather than making a press act: removing a host from a
	list is one mistap away from removing the wrong one.
	"""
	entry = host_registry.host(host_id)
	if entry is None:
		return None

	paused = bool(entry.get("paused"))
	lines = [get_text("settings_host_title", host_alias(host_id))]
	lines.append(f'<code>{html.escape(entry.get("url", ""))}</code>')
	lines.append("")
	if paused:
		# Not asked whether it answers: that is the point of having paused it.
		lines.append(get_text("settings_host_paused"))
	else:
		# Only this host: sweeping the fleet to draw one screen means waiting
		# on every other machine as well.
		ok, reason = host_registry.host_status(host_id)
		lines.append(get_text("settings_host_ok") if ok else get_text("settings_host_failed"))
		if not ok and reason:
			lines.append(f"<blockquote>{reason_text(reason)}</blockquote>")
	if entry.get("local"):
		lines.append("")
		lines.append(get_text("settings_host_is_local"))

	markup = InlineKeyboardMarkup(row_width=1)
	if not paused:
		markup.add(InlineKeyboardButton(get_text("button_host_test"), callback_data=f"settingsHostTest|{host_id}"))
	markup.add(InlineKeyboardButton(get_text("button_host_rename"), callback_data=f"settingsHostRename|{host_id}"))
	# The local host has none of these: the bot itself runs on it, so it can be
	# neither moved elsewhere, nor removed, nor left out of the sweeps.
	if not entry.get("local"):
		markup.add(InlineKeyboardButton(get_text("button_host_change_url"), callback_data=f"settingsHostUrl|{host_id}"))
		markup.add(InlineKeyboardButton(
			get_text("button_host_resume") if paused else get_text("button_host_pause"),
			callback_data=f"settingsHostPause|{host_id}", style=buttons.GREEN if paused else None))
		markup.add(InlineKeyboardButton(get_text("button_host_remove"), callback_data=f"settingsHostRemove|{host_id}", style=buttons.RED))
	_add_navigation(markup, "settingsHosts")
	return "\n".join(lines), markup


def ask_host_url(user_id, host_id):
	"""Asks for a remote host's new URL, saying what it is now."""
	entry = host_registry.host(host_id)
	if entry is None or entry.get("local"):
		send_settings_menu(screen="hosts")
		return
	ask_text_input(user_id, f"host_url:{host_id}", "settings_host_ask_url", back_to="hosts", asked_from=f"host:{host_id}",
				   prompt_args=(host_alias(host_id), html.escape(entry.get("url", ""))))

def _host_url_check(host_id, url):
	"""
	host_registry.probe_new_url, as (same_daemon, None), or (None, why not)
	with the text that says so.
	"""
	try:
		return host_registry.probe_new_url(host_id, url), None
	except host_registry.HostRejected as e:
		debug(f"Rejected new URL {url} for host {host_id}: {e.reason}")
		if e.reason == "same":
			return None, get_text("settings_host_url_same")
		if e.reason in ("local", "missing"):
			return None, get_text("error_invalid_selection")
		key = "settings_host_duplicate" if e.reason == "duplicate" else "settings_host_bad_scheme"
		return None, get_text(key, html.escape(url))
	except host_registry.HostUnavailable as e:
		debug(f"New URL {url} for host {host_id} does not answer: {e.reason}")
		return None, get_text("settings_host_unreachable", html.escape(url), reason_text(e.reason))

def _apply_host_url(host_id, url, same_daemon):
	"""Changes the URL, and returns what to say about it."""
	try:
		host_registry.change_url(host_id, url)
	except host_registry.HostRejected as e:
		debug(f"Could not change host {host_id} to {url}: {e.reason}")
		if e.reason == "duplicate":
			return get_text("settings_host_duplicate", html.escape(url))
		return get_text("error_invalid_selection")
	# Its manager held a client on the old URL; the next use builds one on the
	# new. The event stream follows on the supervisor's next pass.
	forget_manager(host_id)
	if same_daemon is False:
		# What the cache knew was about another machine's containers, and a
		# name they happen to share would have carried it over.
		store.forget_host_updates(host_id)
	return get_text("settings_host_url_changed", host_alias(host_id), html.escape(url))

def _send_host_screen(host_id, prefix):
	"""The host's own screen, led by `prefix`, as a new message."""
	built = build_settings_host(host_id)
	if built is None:
		send_settings_menu(prefix=prefix, screen="hosts")
		return
	text, markup = built
	send_message(message=f"{prefix}\n\n{text}", reply_markup=markup)

def receive_host_url(user_id, host_id, raw):
	"""
	Takes the URL typed for a host, and changes it or asks first.

	Straight away when the new URL reaches the same Docker as the old one:
	the same machine by another way, nothing for anyone to weigh. Otherwise
	it asks, saying why: another Docker, or one it cannot compare because the
	old URL does not answer. Either way what the host keeps —the settings of
	its containers, its schedules— would then apply to the containers of
	whatever machine that is, by name.

	The URL waits for the confirmation in this admin's pending state, never in
	the button: it is not limited to 64 bytes there, and a button cannot be
	made to carry a URL nobody typed.
	"""
	_alias, url = parse_host_definition(raw)
	if not url:
		_send_host_screen(host_id, get_text("settings_host_invalid"))
		return
	same_daemon, refused = _host_url_check(host_id, url)
	if refused:
		_send_host_screen(host_id, refused)
		return
	if same_daemon:
		_send_host_screen(host_id, _apply_host_url(host_id, url, same_daemon))
		return
	markup = InlineKeyboardMarkup(row_width=1)
	markup.add(InlineKeyboardButton(get_text("button_host_url_confirm"), callback_data=f"settingsHostUrlConfirm|{host_id}", style=buttons.GREEN))
	_add_navigation(markup, f"settingsHostUrlCancel|{host_id}")
	key = "settings_host_url_other_daemon" if same_daemon is False else "settings_host_url_unknown_daemon"
	sent = send_message(message=get_text(key, host_alias(host_id), html.escape(url)), reply_markup=markup)
	if sent:
		# With the message that asks: a question asked twice leaves two, and
		# each one confirms its own URL —the one it shows—, not the latest.
		_save_cache("pending_host_url", user_id, asked_here({
			"host": host_id, "url": url, "message": sent.message_id}))

def _pending_host_url(user_id, chat_id, message_id, host_id):
	"""
	The URL a confirmation message holds for this admin, or None: asked by
	another admin, asked again since, or too long ago.
	"""
	pending = answerable(_load_cache("pending_host_url", user_id), chat_id)
	if not pending or pending.get("host") != host_id or pending.get("message") != message_id:
		return None
	return pending

def confirm_host_url(call_id, user_id, chat_id, message_id, host_id):
	"""
	Changes a host's URL once confirmed, checking it all again first: a
	minute later the URL may have stopped answering, or another admin may
	have registered it as a host of its own.

	A tap on a confirmation that is not this admin's pending one only says
	so, and leaves the message alone: in a group it may be another admin's
	question, still waiting for its own answer.
	"""
	pending = _pending_host_url(user_id, chat_id, message_id, host_id)
	if pending is None:
		answer_callback_quietly(call_id, text=alert_text(get_text("settings_host_url_expired")), show_alert=True)
		return
	answer_callback_quietly(call_id)
	_clear_cache("pending_host_url", user_id)
	same_daemon, refused = _host_url_check(host_id, pending.get("url", ""))
	result = refused or _apply_host_url(host_id, pending["url"], same_daemon)
	built = build_settings_host(host_id)
	if built is None:
		render_settings(chat_id, message_id, "hosts")
		return
	text, markup = built
	if superseded(chat_id, message_id):
		send_message(message=result)
		return
	edit_message_text(f"{result}\n\n{text}", chat_id, message_id, reply_markup=markup, opens=True)

def cancel_host_url(call_id, user_id, chat_id, message_id, host_id):
	"""Drops a URL waiting for confirmation, and goes back to the host."""
	if _pending_host_url(user_id, chat_id, message_id, host_id) is None:
		answer_callback_quietly(call_id, text=alert_text(get_text("settings_host_url_expired")), show_alert=True)
		return
	answer_callback_quietly(call_id)
	_clear_cache("pending_host_url", user_id)
	built = build_settings_host(host_id)
	if built is None:
		render_settings(chat_id, message_id, "hosts")
		return
	text, markup = built
	edit_message_text(text, chat_id, message_id, reply_markup=markup, opens=True)

def build_settings_host_remove(host_id):
	"""Confirmation before dropping a host, since it takes its state with it."""
	entry = host_registry.host(host_id)
	if entry is None:
		return None
	markup = InlineKeyboardMarkup(row_width=1)
	markup.add(InlineKeyboardButton(get_text("button_host_remove_confirm"),
									callback_data=f"settingsHostRemoveConfirm|{host_id}", style=buttons.RED))
	_add_navigation(markup, f"settingsHost|{host_id}")
	question = get_text("settings_host_remove_confirm", host_alias(host_id))
	# Whatever this takes down with it gets said before the tap, not after.
	# A schedule naming a host that no longer exists raises on every firing.
	affected = schedule_manager.on_host(host_id)
	if affected:
		listed = bullets(f"<b>{html.escape(task['name'])}</b>" for task in affected)
		question += get_text("settings_host_remove_schedules", listed)
	settings = len(store.container_settings().get(host_id) or {})
	if settings:
		question += get_text("settings_host_remove_containers", settings)
	return question, markup


def parse_host_definition(raw):
	"""
	Reads what someone typed when adding a host.

	Accepts "nas ssh://dgongut@nas" and a bare URL, deriving a name from it in
	that case. One prompt instead of two: asking for a name and then a URL is
	twice the taps for something people paste in one go.

	Returns (alias, url), or (None, None) when there is no usable URL.
	"""
	parts = (raw or "").split()
	if not parts:
		return None, None

	url = next((part for part in parts if "://" in part), None)
	if url is None:
		return None, None

	named = [part for part in parts if part != url]
	# A phone writes the first letter in capitals.
	scheme, remainder = url.split("://", 1)
	url = f"{scheme.lower()}://{remainder}"
	if named:
		return " ".join(named), url

	# No name given: take the host out of the URL, which is what someone would
	# have called it anyway.
	if remainder.startswith("/"):
		return "local", url
	machine = remainder.split("/", 1)[0].split("@")[-1]
	# An IPv6 goes in brackets, with its own colons inside.
	return (machine[1:].split("]")[0] if machine.startswith("[") else machine.split(":")[0]) or url, url


def build_settings_screen(screen):
	"""Builds one of the settings screens by name."""
	# "update_when" and the like are in a question left open by an older version.
	if screen.startswith("update"):
		return build_settings_updates(opened=screen.partition(":")[2])
	if screen == "hosts":
		return build_settings_hosts()
	if screen == "telemetry":
		return build_settings_telemetry()
	if screen.startswith("host:"):
		return build_settings_host(screen.split(":", 1)[1]) or build_settings_hosts()
	return build_settings()

def send_settings_menu(prefix=None, screen="main"):
	"""Sends a settings screen as a new message, optionally led by a confirmation."""
	text, markup = build_settings_screen(screen)
	if prefix:
		text = f"{prefix}\n\n{text}"
	send_message(message=text, reply_markup=markup)

def render_settings(chat_id, message_id, screen="main", prefix=None, opens=True):
	"""
	Paints a settings screen in place, led by what was done from it, when it
	does not show it by itself. Without `opens` it is the one there is, again.
	"""
	text, markup = build_settings_screen(screen)
	if opens and superseded(chat_id, message_id):
		if prefix:
			send_message(message=prefix)
		return
	edit_message_text(f"{prefix}\n\n{text}" if prefix else text, chat_id, message_id, reply_markup=markup, opens=opens)

def render_hosts(chat_id, message_id, origin=None):
	"""
	The hosts, on a message that shows something else: `origin` is the screen
	of /start it is, when it is one. Asking them all takes seconds with one that
	does not answer, and nothing is painted on what was opened meanwhile.
	"""
	text, markup = build_settings_screen("hosts")
	if superseded(chat_id, message_id):
		return
	if origin:
		leave_command_menu(chat_id, message_id)
		set_start_origin(chat_id, message_id, origin)
	edit_message_text(text, chat_id, message_id, reply_markup=markup, opens=True)

def build_language_keyboard(with_back=True, mark_current=True):
	"""
	Language keyboard, with each language named in itself.

	Deliberately not flags: Català and Galego have no flag in Unicode, so two of
	the eight would be left without one, and English would force a choice
	between two countries that both speak it. Someone looking for their language
	scans for the word in their own language anyway.
	"""
	current = language().upper() if mark_current else None
	markup = InlineKeyboardMarkup(row_width=2)
	markup.add(*[
		buttons.choice_button(LANGUAGE_NAMES.get(code, code), code == current, f"settingsSetLanguage|{code}")
		for code in SUPPORTED_LANGUAGES
	])
	# Nothing on the first run: there is no previous screen to go back to, and
	# closing would leave the bot with no language chosen.
	if with_back:
		_add_navigation(markup, "settings")
	return markup

def show_settings_language(chat_id, message_id):
	"""Language picker reached from the settings menu."""
	edit_message_text(title(get_text("button_settings_language")), chat_id, message_id,
					reply_markup=build_language_keyboard(), opens=True)

def ask_initial_language():
	"""
	Asks which language to use, on a brand new install only.

	Nothing is marked as current and there is no way back, because at this point
	there is no previous choice to go back to: the default is a fallback the user
	never picked. Choosing repaints the message as the settings menu, so the
	first thing they see is where the rest of the settings live.
	"""
	debug("New install with no language configured: asking for one")
	send_message(message=get_text("settings_choose_language"),
				reply_markup=build_language_keyboard(with_back=False, mark_current=False))

def show_settings_columns(chat_id, message_id):
	"""Column picker, capped at what a Telegram keyboard row holds comfortably."""
	current = button_columns()
	markup = InlineKeyboardMarkup(row_width=4)
	markup.add(*[
		buttons.choice_button(str(columns), columns == current, f"settingsSetColumns|{columns}")
		for columns in range(1, 5)
	])
	_add_navigation(markup, "settings")
	edit_message_text(title(get_text("button_settings_columns")), chat_id, message_id, reply_markup=markup, opens=True)

# How long a group's answer to "can the bot read loose text here" is trusted.
# Becoming admin is not something the bot hears about, so it has to expire.
_READS_GROUP_TEXT_TTL = 600
_reads_group_text = {}

def reads_loose_text(chat_id):
	"""
	Whether a message typed in `chat_id` without replying reaches the bot.

	Always in a private chat. In a group, only when BotFather's privacy mode is
	off or the bot is an administrator there: otherwise Telegram delivers it
	commands, buttons and replies to its own messages, and nothing else. A
	value typed as a plain message was lost without a trace, and the person
	was left waiting for an answer to something the bot never saw.

	Unknown counts as yes, so a failed lookup leaves the question as it was.
	"""
	try:
		chat_id = int(chat_id)
	except (TypeError, ValueError):
		return True
	if chat_id > 0:
		return True
	cached = _reads_group_text.get(chat_id)
	if cached and time.time() - cached[1] < _READS_GROUP_TEXT_TTL:
		return cached[0]
	try:
		me = bot_identity()
		reads = bool(getattr(me, "can_read_all_group_messages", False)) or \
			bot.get_chat_member(chat_id, me.id).status in ("administrator", "creator")
	except Exception as e:
		debug(f"Could not tell whether I read loose text in chat {chat_id}: {e}")
		return True
	if not reads:
		debug(f"Chat {chat_id}: I only see replies to my messages, so typed answers are asked for as replies")
	_reads_group_text[chat_id] = (reads, time.time())
	return reads

def typed_prompt(key, *args):
	"""
	A question answered by typing, with a note to reply to it when typing
	alone would not reach the bot.
	"""
	text = get_text(key, *args)
	if not reads_loose_text(get_reply_chat_id()):
		text += f"\n\n{get_text('reply_to_answer')}"
	return text

def ask_mute(user_id, wrong=""):
	"""
	Asks for how long to mute. Already muted, it says until when and offers
	the sound back, which took typing a 0. `wrong` is what was wrong with the
	last answer.
	"""
	left = _mute_until() - time.time()
	lengths = [InlineKeyboardButton(human_duration(minutes * 60).capitalize(), callback_data=f"muteFor|{minutes}") for minutes in MUTE_CHOICES]
	lengths.append(InlineKeyboardButton(get_text("button_mute_until", f"{MUTE_UNTIL_HOUR:02d}:00"), callback_data=f"muteFor|{MUTE_UNTIL}"))
	lengths = [tuple(lengths[start:start + 2]) for start in range(0, len(lengths), 2)]
	if left <= 0:
		ask_text_input(user_id, "mute_minutes", "mute_ask_minutes", back_to=None, note=wrong, answers=lengths)
		return
	until = time_ago(_mute_until(), get_text("time_in", human_duration(left)))
	note = "\n".join(filter(None, (wrong, footer(get_text("mute_active", until)))))
	ask_text_input(user_id, "mute_minutes", "mute_ask_minutes", back_to=None, note=note,
					answers=[InlineKeyboardButton(get_text("button_unmute"), callback_data="unmute", style=buttons.GREEN)] + lengths)

# How long /mute offers to be quiet for, in minutes, and until what time: the
# next one, whether it is tomorrow's or, past midnight, today's.
MUTE_CHOICES = (15, 60, 480)
MUTE_UNTIL_HOUR = 8
MUTE_UNTIL = "until"

def mute_for(value, now=None):
	"""Mutes for what one of the buttons of ask_mute says. Whether it was one of them."""
	if value == MUTE_UNTIL:
		now = now or datetime.now()
		end = now.replace(hour=MUTE_UNTIL_HOUR, minute=0, second=0, microsecond=0)
		if end <= now:
			end += timedelta(days=1)
		# In real time: the night the clock changes has an hour more, or less.
		minutes = math.ceil((end.timestamp() - now.timestamp()) / 60)
	elif value in map(str, MUTE_CHOICES):
		minutes = int(value)
	else:
		return False
	mute(minutes, asked=True)
	return True

def ask_text_input(user_id, field, prompt_key, back_to="main", prompt_args=(), note="", answers=(), asked_from=None):
	"""
	Asks for a value that has to be typed rather than picked.

	`back_to` names the settings screen to return to once answered, or is None
	for /mute, which is reached from the main menu and has nothing to go back
	to. `asked_from` is the one its Back goes to, when it is not the same.
	`prompt_args` fill the prompt's placeholders, `note` goes under it and
	`answers` are the buttons that spare typing it.
	"""
	debug(f"Running command: ask_text_input({field}) for user {user_id}")
	if back_to:
		markup = _add_navigation(InlineKeyboardMarkup(row_width=1), "cancelTextInput")
	else:
		markup = question_keyboard(*answers)
	# Before sending it, which hands it over to the question's own message.
	origin = pending_start_origin()
	text = typed_prompt(prompt_key, *prompt_args)
	sent = send_message(message=f"{text}\n{note}" if note else text, reply_markup=markup)
	if sent:
		save_text_input_state(user_id, field, sent.message_id, back_to, origin, asked_from)

def question_keyboard(*answers, back_callback=PREVIOUS_SCREEN):
	"""
	A question's keyboard: its answers, a row each —or several, in a tuple—,
	and under them the way back to the screen it was asked from, and out.
	"""
	markup = InlineKeyboardMarkup(row_width=1)
	for answer in answers:
		markup.row(*(answer if isinstance(answer, tuple) else (answer,)))
	return _add_navigation(markup, back_callback)

def dead_end(message, back=PREVIOUS_SCREEN, answers=()):
	"""
	Says why a screen cannot be shown —its host does not answer, its list
	expired— where the one that led to it was. With the way back to that one,
	to try again or somewhere else, and out: said alone, it took the place of
	the menu and left no button to press. `back` is another screen to go to,
	or None for one there is no use going back to; `answers`, buttons of its own.
	Said over a menu opened from /start, that menu still goes back there.
	"""
	vacant = getattr(_reply_context, "vacant", None)
	origin = start_origin(*vacant) if vacant else None
	if back == PREVIOUS_SCREEN:
		pressed = _pressed_message(*vacant) if vacant else None
		if not pressed or not pressed["rows"]:
			back = None
	markup = question_keyboard(*answers, back_callback=back) if back else InlineKeyboardMarkup(row_width=1).add(
		*answers, InlineKeyboardButton(get_text("button_close"), callback_data="cerrar"))
	sent = send_message(message=message, reply_markup=markup)
	if sent and origin:
		set_start_origin(sent.chat.id, sent.message_id, origin)
	return sent

def reason_text(why):
	"""Why a host cannot be used: in the user's language when the words are the bot's own, and Docker's in a few when not."""
	if isinstance(why, host_registry.OwnReason):
		return get_text(why.key, *why.values)
	return html.escape(host_registry.plain_reason(why or "?"))

def host_unusable(host_id, why, key="host_unreachable"):
	"""What is said of a host that something was asked of and could not be: that it does not answer, or that the bot does not go to it."""
	if isinstance(why, host_registry.NotInUse):
		return get_text("host_not_in_use", host_alias(host_id) if host_registry.host(host_id) else get_text("host_unknown"), reason_text(why))
	return get_text(key, host_alias(host_id), reason_text(why))

def host_is_silent(host_id, why, back=PREVIOUS_SCREEN):
	"""As dead_end, for a host that does not answer."""
	return dead_end(host_unusable(host_id, why), back=back)

def silent_lines(entries):
	"""
	The hosts that do not answer, as a list, for a screen that has nothing of
	theirs. As loose lines, the first was taken for the host the message is of,
	and its name went under what is said of it.
	"""
	return bullets([f"🖥️ <b>{host_alias(entry['id'])}</b> · {get_text('starting_host_silent')}" for entry in entries])

def say_all_updated(host_id=None, back=None):
	"""
	What /updateall answers with nothing waiting, or only of a host. It reads
	what the last check found, so it says when that was, and offers to look now.
	`back` as in send_update_list.
	"""
	checked = store.last_update_check()
	text = (host_label(host_id) if host_id else "") + get_text("already_updated_all" if checked else "updates_never_checked")
	try:
		moment = datetime.fromisoformat(checked).timestamp() if checked else None
	except ValueError:
		moment = None
	if moment:
		text += "\n" + footer(f"🕐 {get_text('info_last_check')}: {time_ago(moment, get_text('info_ago', human_duration(time.time() - moment)))}")
	markup = InlineKeyboardMarkup(row_width=1).add(
		InlineKeyboardButton(get_text("button_check_now"), callback_data="checkAll"))
	if back:
		_add_navigation(markup, back)
	else:
		markup.add(InlineKeyboardButton(get_text("button_close"), callback_data="cerrar"))
	return nothing_to_show(text, reply_markup=markup, back=back)

def nothing_to_show(text, silent=None, reply_markup=None, back=None):
	"""
	Says a list came out empty, unless it is that nobody answered: with Docker
	down it said that everything was up to date. `silent` are the hosts known
	not to answer, asked here when nobody knows. `back` is where to go back to
	from the only host not answering, when it is not the screen pressed.
	"""
	configured = host_registry.hosts()
	answers = host_registry.status_snapshot() if silent is None else {}
	if silent is None:
		silent = [entry for entry in configured if not answers.get(entry["id"], (False, ""))[0]]
	if silent and len(silent) == len(configured) == 1:
		host_id = configured[0]["id"]
		ok, reason = answers.get(host_id) or host_registry.host_status(host_id)
		return host_is_silent(host_id, reason if not ok else host_registry.NoAnswer(host_registry.PROBE_TIMEOUT_SECONDS), back or PREVIOUS_SCREEN)
	return send_message(message=nothing_text(text, silent), reply_markup=reply_markup)

def nothing_text(text, silent):
	"""What nothing_to_show says: that there is nothing, unless nobody answered, and which hosts did not."""
	said = [] if silent and len(silent) == len(host_registry.hosts()) else [text]
	return "\n\n".join(said + ([silent_lines(silent)] if silent else []))

# How much of the log a message shows. The end of it: Docker says why last.
LOG_SHOWN_MAX_CHARS = 2500

def with_log(text):
	"""
	A text that says something failed, with what the bot's log says about it
	folded underneath. As it is when the log has nothing. Told once: the next
	failure of the same press shows its own.
	"""
	lines = "\n".join(recent_failures())
	forget_failures(shown=True)
	return f"{text}\n{folded_log(lines)}" if lines else text

def folded_log(lines):
	"""Lines of the bot's log, unfolding. The end of them when they are too many."""
	if len(lines) > LOG_SHOWN_MAX_CHARS:
		lines = "…" + lines[-LOG_SHOWN_MAX_CHARS:]
	return folded("📄 " + get_text("bot_log"), f"<pre>{html.escape(lines)}</pre>")

def failure_text(key, *args):
	return with_log(get_text(key, *args))

def drop_typed_questions(user_id, message_id, chat_id):
	"""
	Forgets what was asked to be typed in a message, once a button of it is
	pressed: whichever it is, the question is left, and the next message is no
	answer to it. Whoever it was asked: in a group any administrator can take
	another's question away, and what they wrote next was taken for the answer.

	Returns the state of the settings question that was in it, if there was one.
	"""
	left = None
	for user in {str(user_id), *map(str, ADMIN_IDS)}:
		for load, clear in ((load_command_request_state, clear_command_request_state),
							(load_port_check_request_state, clear_port_check_request_state),
							(load_text_input_state, clear_text_input_state)):
			pending = load(user)
			# In that chat: a private one and a group number their messages apart.
			if (isinstance(pending, dict) and pending.get("deleteMessage") == message_id
					and str(pending.get("asked_in")) == str(chat_id)):
				clear(user)
				left = pending if "field" in pending else left
	return left

def save_text_input_state(user_id, field, delete_message_id, back_to="main", origin=None, asked_from=None):
	_save_cache("pending_text_input", user_id, asked_here({
		"field": field,
		"deleteMessage": delete_message_id,
		"back_to": back_to,
		"asked_from": asked_from,
		# The screen of /start the question was reached from, for the menu
		# that follows the answer.
		"origin": origin,
	}))

def load_text_input_state(user_id):
	return _load_cache("pending_text_input", user_id)

def clear_text_input_state(user_id):
	_clear_cache("pending_text_input", user_id)

def apply_settings_text_value(field, raw):
	"""
	Validates and stores a typed setting: what to say of it, and whether it
	was stored. Said on the screen it goes back to, refused or not: a refusal in
	a message of its own had the whole screen sent again under it.
	"""
	if field == "check_update_every_hours":
		try:
			hours = as_interval_hours(raw)
		except ValueError:
			return get_text("settings_invalid_interval"), False
		store.set("bot.check_update_every_hours", hours)
		# Asked from among the intervals, so answering it is choosing it.
		check_by_interval()
		return get_text("settings_updated"), True

	if field == "check_update_time":
		try:
			cron = parse_update_time(raw)
		except ValueError:
			return get_text("settings_invalid_update_time"), False
		times = update_check_times()
		if cron in times:
			return get_text("settings_update_time_repeated", html.escape(describe_update_time(cron))), False
		if not add_update_time(cron):
			return get_text("settings_update_times_full", MAX_UPDATE_TIMES), False
		return get_text("settings_updated"), True

	if field == "host_add":
		alias_name, url = parse_host_definition(raw)
		# Each refusal is logged as well as answered: the answer goes to the
		# chat, and a /logfile sent to ask for help used to show nothing at all
		# about a host that would not add.
		if not url:
			debug(f"Rejected host definition [{raw}]: no URL in it")
			return get_text("settings_host_invalid"), False
		try:
			entry = host_registry.add_host(alias_name, url)
		except host_registry.HostRejected as e:
			# Nothing was tried: it is what was typed that cannot be registered.
			debug(f"Rejected host {url}: {e.reason}")
			key = ("settings_host_duplicate" if e.reason == "duplicate"
				   else "settings_host_bad_scheme")
			return get_text(key, html.escape(url)), False
		except host_registry.HostUnavailable as e:
			# Rejected at the point of adding, while the connection details are
			# still in front of the person typing them.
			debug(f"Could not add host {url}: {e.reason}")
			return get_text("settings_host_unreachable", html.escape(url), reason_text(e.reason)), False
		return get_text("settings_host_added", html.escape(entry["alias"])), True

	if field.startswith("host_rename:"):
		host_id = field.split(":", 1)[1]
		new_alias = raw.strip()
		if not new_alias:
			return get_text("settings_host_invalid"), False
		if not host_registry.rename_host(host_id, new_alias):
			return get_text("error_invalid_selection"), False
		return get_text("settings_updated"), True

	if field == "notification_channel":
		# Verify the bot can actually post there before saving it. Storing an
		# id it cannot post to would send every notification into the void,
		# with nothing in the interface to explain why. Reaching the chat was
		# not enough: a public channel answers to anyone, member or not, and
		# an administrator without the right to post can see it too. So a
		# message is posted, which also shows the channel it works.
		try:
			bot.send_message(raw, get_text("settings_channel_test"))
		except Exception as e:
			debug(f"Rejected notification channel {raw}: {e}")
			return get_text("settings_channel_unreachable", html.escape(raw)), False
		store.set("bot.notification_channel", raw)
		return get_text("settings_updated"), True

	warning(f"Unknown setting field: {field}")
	return get_text("error_invalid_selection"), False

# --- MENÚ PRINCIPAL (/start) ---------------------------------------------
#
# Commands grouped by what someone is trying to do, each group folded. All in
# sight would be 21 buttons: the wall of text the menu used to be, only with
# bigger targets and more scrolling.
#
# Labels come from the locale files, so this structure needs no translating.
START_CATEGORY_COMMANDS = {
	"containers": ("list", "run", "stop", "restart", "delete"),
	"diagnose": ("logs", "logfile", "info", "exec"),
	"updates": ("checkupdate", "updateall", "changetag"),
	"system": ("prune", "ports", "compose"),
	"automation": ("schedule", "mute"),
	"about": ("version", "donate", "donors"),
}

# How long a screen waits to say how many containers each host has.
COUNTING_SECONDS = 8

def containers_by_host():
	"""
	How many containers each host that answers has, by id: None for one that
	answers but does not say in time, which is slow and not down.
	"""
	answers = {}
	# Beside the listings, which ask it too and share the check: one after the
	# other, a machine unplugged was waited for twice.
	asking = threading.Thread(target=lambda: answers.update(host_registry.status_snapshot()), daemon=True)
	asking.start()
	try:
		totals = {entry["id"]: len(containers) for entry, _owner, containers
					in hosts_with_containers(list_deadline_seconds=COUNTING_SECONDS)}
	except Exception as e:
		debug(f"Could not count the containers of the hosts: {e}")
		totals = {}
	asking.join(COUNTING_SECONDS)
	return {**{host_id: None for host_id, (ok, _reason) in list(answers.items()) if ok}, **totals}

def hosts_table(configured, totals):
	"""Each host with whether it answers and what it has, from containers_by_host. A paused one is asked nothing."""
	rows = []
	for entry in configured:
		total = totals.get(entry["id"])
		state = "starting_host_paused" if entry.get("paused") else "starting_host_up" if entry["id"] in totals else "starting_host_silent"
		rows.append((f"<b>{host_alias(entry['id'])}</b>", get_text(state),
					"" if total is None else get_text("containers_count_one") if total == 1 else get_text("containers_count", total)))
	return table(rows)

def build_starting_message():
	"""
	What the bot says when it comes up.

	It used to report two of the eight settings — whether it checks for
	updates, and whether menus stay open for multi-selection — because those
	were the two environment variables 4.x had. With `/settings` in place that
	is just inheritance: a menu preference has no business in a boot report,
	and anyone can read the rest from the menu.

	What a boot report is for is the part you can only learn here, and the part
	most likely to be wrong after a change: whether it reached your machines.
	So the hosts are the body of it now.

	Reachability comes from the parallel snapshot with a deadline, not from
	listing each host in turn: a machine that is unplugged would otherwise hold
	the message — and with it the start of polling — for its whole timeout.
	"""
	lines = [title(f"🫡 {html.escape(own_container_name() or 'docker-controller-bot')}", 1), title(f"⚙️ v{VERSION}", 3), ""]

	configured = host_registry.hosts()
	if len(configured) <= 1:
		# The golden rule: with one host there is no host level to speak of, so
		# this reads as it always did — what it can see, and nothing about
		# machines.
		try:
			containers = manager(host_registry.local_host_id()).list_containers()
			running = sum(1 for c in containers if c.status in ("running", "restarting"))
			lines.append(get_text("starting_containers", len(containers), running,
									len(containers) - running))
		except Exception as e:
			debug(f"Could not count containers at start-up: {e}")
			lines.append(get_text("starting_no_docker"))
	else:
		lines.append(hosts_table(configured, containers_by_host()))

	lines.append("")
	lines.extend(_migration_notices())

	# Said here because the bot has just come up with the user's hosts and
	# choices missing, and the log is not where anyone looks for why.
	unreadable = store.settings_unreadable()
	if unreadable:
		lines.append(get_text("starting_settings_unreadable", store.settings_path(), html.escape(unreadable)))
		lines.append("")
	if schedule_manager.set_aside:
		lines.append(get_text("starting_schedules_unreadable", schedule_manager.set_aside))
		lines.append("")
	if schedule_manager.ignored:
		lines.append(get_text("starting_schedules_ignored", len(schedule_manager.ignored), schedule_manager.full_path))
		lines.append("")

	# The one setting that belongs here: it is the only one that changes what
	# the bot does on its own while nobody is looking.
	checks = (update_schedule_text("starting_updates_on", "starting_updates_at") if store.get("bot.check_updates")
				else get_text("starting_updates_off"))
	lines.append(footer(f'{checks}<br>{get_text("channel")}'))
	return "\n".join(lines)


def _migration_notices():
	"""
	What the user has to do to their docker-compose, as paragraphs of the
	start message, each followed by its blank line.

	Said here and not only in the log, because every one of them needs an edit
	only the compose's owner can make, and the log is not where anyone looks.
	The path comes first: it is the edit that matters, and cleaning up the
	variables can go in the same one.
	"""
	notices = []
	if not store.is_persistent():
		# Nothing survives a recreate, so this is the only thing worth saying:
		# the old path would not help either, and the settings file is seeded
		# again on every start, so "imported" would repeat on every one.
		notices.append(get_text("starting_not_persistent", store.CONFIG_ROOT))
	else:
		# With only /app/schedule mapped, /app/config is inside the image, so
		# copying the files there would put them somewhere the next recreate
		# deletes. The volume mapping is the migration.
		if store.uses_legacy_root():
			notices.append(get_text("starting_legacy_volume", store.LEGACY_ROOT, store.CONFIG_ROOT))
		if _migration.imported:
			notices.append(get_text("starting_env_imported"))
		ignored = [f"<code>{name}</code>" for name in _migration.ignored]
		if len(ignored) == 1:
			notices.append(get_text("starting_env_ignored", ignored[0]))
		elif ignored:
			notices.append(get_text("starting_env_ignored_many", ", ".join(ignored)))
	return [line for notice in notices for line in (notice, "")]


def state_counts(containers):
	"""
	How many are running, stopped and, if any, paused, as (what, how many, the
	one of PICKER_ACTIONS that lists them). Every one is in one of them.
	"""
	running = sum(1 for c in containers if c.status in ("running", "restarting"))
	paused = sum(1 for c in containers if c.status == "paused")
	return ([(get_text("start_running"), running, "Stop"), (get_text("start_stopped"), len(containers) - running - paused, "Run")]
			+ ([(f"🟠 {get_text('info_paused')}", paused, "Run")] if paused else []))

def _start_summary():
	"""
	Container counts for the header, across every reachable host.

	The host count is only shown when there is more than one: with a single
	host saying "servers: 1" is noise about a concept that machine's owner
	never had to think about.

	When some host is not answering the header says so as a fraction rather
	than counting only what replied — the container totals are missing that
	machine's containers, and a bare number would present a partial count as
	the whole picture.

	None when nothing answers at all: a header claiming zero containers would
	read as "everything is gone" rather than "I cannot see anything".
	"""
	try:
		sections = hosts_with_containers()
		containers = [container
					for _, _, host_containers in sections
					for container in host_containers]
		waiting = sum(1 for entry, _owner, found in sections for container in found if update_available(container, entry["id"]))
		configured = host_registry.hosts()
		if not sections and configured:
			return get_text("starting_no_docker")
		if not containers and configured:
			return None
	except Exception as e:
		debug(f"Could not count containers for the start menu: {e}")
		return None
	# Each opens what can be done with what it counts, as long as there is any
	# it can be done with: the bot itself, running alone, cannot be stopped.
	rows = [(get_text("start_containers"), len(containers), "startCommand|list")]
	rows += [(what, how_many, f"startCommand|{action.lower()}" if _with_something_to_offer(action, sections) else None)
				for what, how_many, action in state_counts(containers)]
	if waiting:
		rows.append((f"⬆️ {get_text('status_updates')}", waiting, "startCommand|updateall"))
	if len(configured) > 1:
		rows.append((get_text("start_servers"), len(configured) if len(sections) == len(configured)
					else f"{len(sections)}/{len(configured)}", "startHosts"))
	return table([(buttons.link(what, does) if how_many and does else what, how_many) for what, how_many, does in rows])

def _start_button(command):
	return InlineKeyboardButton(get_text(f"start_cmd_{command}"), callback_data=f"startCommand|{command}")

def build_start_menu(opened="containers"):
	"""
	The first screen: what the bot is watching, and every command, folded by
	category. A category of its own screen was a trip to the bot to show what
	was known already; unfolding is up to the app. `opened` is the one shown
	unfolded: the one of the command it comes back from.
	"""
	parts = [get_text("start_title"), _start_summary()]
	parts += [folded(get_text(f"start_cat_{category}"), buttons.rows([_start_button(name) for name in commands], button_columns()),
						opened=category == opened) for category, commands in START_CATEGORY_COMMANDS.items()]
	markup = InlineKeyboardMarkup(row_width=2)
	markup.row(_start_button("settings"), InlineKeyboardButton(get_text("button_close"), callback_data="cerrar"))
	return "\n".join(filter(None, parts)), markup

def send_start_menu():
	"""Sends the main menu as a new message."""
	text, markup = build_start_menu()
	send_message(message=text, reply_markup=markup)

def render_start_menu(chat_id, message_id, category=None):
	"""Paints the menu again on its message, with the category a command was opened from unfolded."""
	text, markup = build_start_menu(category) if category in START_CATEGORY_COMMANDS else build_start_menu()
	if superseded(chat_id, message_id):
		return
	leave_command_menu(chat_id, message_id)
	edit_message_text(text, chat_id, message_id, reply_markup=markup, opens=True)


def render_start_hosts(chat_id, message_id):
	"""The hosts of /settings, on the menu's message, and back to it."""
	render_hosts(chat_id, message_id, origin=START_ORIGIN_HOSTS)


# --- THE WAY BACK TO /start -----------------------------------------------
#
# A command opened from /start takes the menu's own message instead of a new
# one, and remembers which screen it came from. Every keyboard painted on that
# message afterwards gets a Back to that screen, added where messages are sent
# and edited rather than in each of the builders. A command typed by hand goes
# back to the screen its button is on, as if it had been pressed there: the
# menu is one place, however it was reached.

START_ORIGIN_ROOT = "root"
# The hosts of /settings, opened from how many there are in the menu: they go
# back to it, and not to the settings nobody came through.
START_ORIGIN_HOSTS = "hosts"

def _start_origin_key(chat_id, message_id):
	return f"start_origin_{chat_id}_{message_id}"

def start_origin_for(command):
	"""The /start screen a command's button is on: its category, or the first one."""
	for category, commands in START_CATEGORY_COMMANDS.items():
		if command in commands:
			return category
	return START_ORIGIN_ROOT

def set_start_origin(chat_id, message_id, origin):
	write_cache_item(_start_origin_key(chat_id, message_id), origin)

def start_origin(chat_id, message_id):
	"""The /start screen a message was opened from, or None when it was not."""
	origin = read_cache_item(_start_origin_key(chat_id, message_id))
	if origin in (START_ORIGIN_ROOT, START_ORIGIN_HOSTS) or origin in START_CATEGORY_COMMANDS:
		return origin
	return None

def clear_start_origin(chat_id, message_id):
	delete_cache_item(_start_origin_key(chat_id, message_id))

def start_back_callback(origin):
	return "startMenu" if origin in (START_ORIGIN_ROOT, START_ORIGIN_HOSTS) else f"startCategory|{origin}"

def _closes(markup):
	"""The button that closes a keyboard's message, or None when it has none."""
	if not isinstance(markup, InlineKeyboardMarkup):
		return None
	for row in markup.keyboard:
		for button in row:
			if button.callback_data == "cerrar":
				return button
	return None

def add_start_back(markup, origin):
	"""
	The keyboard with a Back to the /start screen it was opened from.

	Only on a screen that has no Back of its own: a project's list goes back
	to the host's, and that one is the first of its command, which is where
	this goes. Beside the button that closes, in the last row, as every other
	Back. A keyboard that closes nothing is a question or a result, not a menu.
	And /start itself, painted again by the Back of a question asked over it,
	has nowhere to go back to.
	"""
	close = _closes(markup)
	if close is None or not origin or any(str(button.callback_data).startswith("startCommand|") for row in markup.keyboard for button in row):
		return markup
	back_label = get_text("button_back")
	if origin == START_ORIGIN_HOSTS:
		markup = InlineKeyboardMarkup(row_width=markup.row_width, keyboard=[
			[InlineKeyboardButton(back_label, callback_data=start_back_callback(origin)) if button.callback_data == "settings" else button for button in row]
			for row in markup.keyboard])
	if any(button.text == back_label for row in markup.keyboard for button in row):
		return markup
	rows = [[button for button in row if button is not close] for row in markup.keyboard]
	rows = [row for row in rows if row]
	rows.append([InlineKeyboardButton(back_label, callback_data=start_back_callback(origin)), close])
	return InlineKeyboardMarkup(keyboard=rows, row_width=markup.row_width)

def with_start_back(chat_id, message_id, markup):
	"""The keyboard for a message, with the way back to /start when it came from there."""
	if _closes(markup) is None:
		return markup
	return add_start_back(markup, start_origin(chat_id, message_id))

def start_dead_end_markup(chat_id, message_id):
	"""
	The keyboard for a screen where nothing is left to pick: the way back to
	/start, when it was opened from there, and out.
	"""
	origin = start_origin(chat_id, message_id)
	return question_keyboard(back_callback=start_back_callback(origin)) if origin else create_simple_keyboard("button_close")

def hand_over_start_menu(chat_id, origin, message_id=None, any_keyboard=False):
	"""
	Offers the menu being left to the first menu sent while this press is
	handled: it is painted on `message_id` rather than sent, and goes back to
	`origin`. Without a message —it is gone already— only the way back passes,
	and only to a menu unless `any_keyboard`: a screen that just closes, as
	/list, is a result when it follows a press and a menu when it was asked for.
	"""
	_reply_context.start_menu = {"chat": chat_id, "message": message_id, "origin": origin,
								"any_keyboard": any_keyboard} if origin else None

def pending_start_origin():
	"""The /start screen a menu sent now would go back to, or None."""
	slot = getattr(_reply_context, "start_menu", None)
	return slot["origin"] if slot else None

def withdraw_start_menu():
	_reply_context.start_menu = None

def _claim_start_menu(chat_id, reply_markup, text=""):
	slot = getattr(_reply_context, "start_menu", None)
	if not slot or str(slot["chat"]) != str(chat_id) or _closes(reply_markup) is None:
		return None
	if slot["message"] and moved_on(chat_id, slot["message"]):
		slot["message"] = None
	# With the menu already gone, only another menu takes its way back. What
	# an action answers —what a prune freed— closes and nothing else, and a
	# Back on it would paint the menu over the record of what was done. The
	# buttons in its text count: a list with only projects has them there.
	if (not slot["message"] and not slot.get("any_keyboard")
			and sum(len(row) for row in buttons.plain_markup(text, reply_markup).keyboard) < 2):
		return None
	_reply_context.start_menu = None
	if slot["message"]:
		_paints_its_own(chat_id, slot["message"])
	return slot

def _give_up_start_menu_message(reply_markup):
	"""
	For a menu that takes several messages: the one it would have been painted
	on is above where its pieces go, so it is removed and the menu sent whole.
	The one being left takes the first piece, if nothing was sent below it.
	"""
	vacant = getattr(_reply_context, "vacant", None)
	if vacant and last_sent(vacant[0]) != vacant[1]:
		drop_vacant_message()
	slot = getattr(_reply_context, "start_menu", None)
	if slot and slot["message"] and _closes(reply_markup) is not None:
		if not moved_on(slot["chat"], slot["message"]):
			clear_start_origin(slot["chat"], slot["message"])
			delete_message(slot["message"], slot["chat"])
		slot["message"] = None

def leave_command_menu(chat_id, message_id):
	"""Forgets what a command kept against a message that goes back to /start."""
	if read_cache_item(f"update_data_{chat_id}_{message_id}") is not None:
		clear_update_data(chat_id, message_id)
	clear_container_cache(chat_id, message_id)
	clear_multi_action(chat_id, message_id)
	clear_container_list(chat_id, message_id)
	clear_info_cache(chat_id, message_id)
	delete_cache_item(picker_page_key(chat_id, message_id))
	delete_cache_item(host_level_key(chat_id, message_id))
	clear_start_origin(chat_id, message_id)
	delete_companions(chat_id, message_id)
	log_followers.drop(chat_id, message_id)


# Commands, filled in by importing the module that defines them. The core does
# not import it: the dependency has to go one way, or the module that needs
# everything here could not be imported from here.
COMMAND_ACTIONS = {}


def register_command(name, action):
	"""Registers the function that runs when `name` is typed or pressed."""
	if name in COMMAND_ACTIONS:
		raise ValueError(f"Command {name} is already registered")
	COMMAND_ACTIONS[name] = action


def bot_identity():
	"""
	The bot's own Telegram user, asked once.

	Every command compared against it, several times each, and every
	get_me() is a round trip to Telegram that cannot change the answer.
	"""
	global _bot_identity
	if _bot_identity is None:
		_bot_identity = bot.get_me()
	return _bot_identity

_bot_identity = None

def parse_command(text):
	"""
	Splits a command message into (command, addressee).

	By any whitespace, as telebot does when it matches the handler: split on
	spaces alone, "/logs" followed by a newline and a name came out as one
	word, which matched no command and was counted with the name inside.
	"""
	first = text.split(maxsplit=1)[0] if text and text.strip() else ""
	command, _, addressee = first.partition("@")
	return command, addressee

@bot.message_handler(commands=["start", "list", "run", "stop", "restart", "delete", "exec", "checkupdate", "updateall", "changetag", "logs", "logfile", "compose", "mute", "schedule", "settings", "info", "version", "donate", "donors", "prune", "ports"])
@with_reply_context
def command_controller(message):
	userId = message.from_user.id
	comando, addressee = parse_command(message.text)
	# Telebot matches "/stop@AnotherBot" too, since it drops the suffix. In a
	# group with several bots that one is for someone else, and 4.x ignored it.
	if addressee and addressee.lower() != (bot_identity().username or "").lower():
		debug(f"Command {comando}@{addressee} ignored: it is for another bot")
		return
	if not is_allowed_origin(message.chat, userId):
		debug(f"Command {comando} ignored: chat {message.chat.id} is neither an administrator private chat nor TELEGRAM_GROUP")
		return

	messageId = message.id
	message_thread_id = topic_of(message)
	debug(f"COMMAND: {comando} | USER: {userId} | CHAT: {message.chat.id} | THREAD: {message_thread_id}")

	# The topic filter only applies to groups: a private chat with the bot has no
	# topics, so commands sent there must always be accepted
	if message.chat.type != "private" and message_thread_id != TELEGRAM_THREAD and (not message.reply_to_message or message.reply_to_message.from_user.id != bot_identity().id):
		return

	if not is_admin(userId):
		tell_not_admin(userId, message.from_user.username)
		return

	# Typed, a command goes back to the screen of /start its button is on, as
	# if it had been pressed there. /start is that menu, and goes nowhere.
	if comando != "/start":
		hand_over_start_menu(message.chat.id, start_origin_for(comando.lstrip("/")), any_keyboard=True)

	container_id = None
	container_name = None
	# Only the commands that act on a container look one up: the argument is
	# searched for on every host, which is wasted on /list or /prune. And only
	# once the sender is known to be an administrator: before, anyone in the
	# group typing a name two hosts share got the picker, hosts and all.
	if comando in COMMAND_PICKERS:
		argument = " ".join(message.text.split()[1:])
		if argument:
			# Searched across every host. Names rarely repeat between machines,
			# and when they do the user is asked rather than guessed at.
			container_id, container_name, candidates = resolve_container_argument(argument)
			if candidates:
				send_container_disambiguation(COMMAND_PICKERS[comando], container_name, candidates)
				return
			if not container_id:
				# Said on the list that opens instead of it.
				_reply_context.not_found = container_name
			if container_id:
				debug(f"Argument {argument!r} resolved to {container_id}")
				# Named, it is the action that answers: what closes and
				# nothing else is its result, not a menu.
				hand_over_start_menu(message.chat.id, start_origin_for(comando.lstrip("/")))

	# /start is the menu itself. Everything else goes through the table, so a
	# typed command and its button in that menu run the same function.
	if comando == "/start":
		count_usage("cmd_start")
		send_start_menu()
		return

	action = COMMAND_ACTIONS.get(comando)
	if action is None:
		debug(f"No action registered for {comando}")
		return
	# Counted by the table entry and never by what was typed: only a name the
	# table knows can reach the statistics.
	count_usage(f"cmd_{comando.lstrip('/')}")
	delete_message(messageId)

	argument = None
	parts = message.text.split(maxsplit=1)
	if len(parts) > 1:
		argument = parts[1].strip() or None

	action(user_id=userId, chat_id=message.chat.id, container_id=container_id,
			container_name=container_name, argument=argument)

def answer_callback_quietly(callback_id, text=None, show_alert=False):
	"""
	Stops Telegram's spinner on a button, tolerating a failure to do so.

	This is presentation: it acknowledges the press. Letting it abort the
	handler meant a dropped connection to Telegram turned an action into
	nothing at all, which is far worse than a spinner that keeps turning for a
	few seconds.
	"""
	try:
		bot.answer_callback_query(callback_id, text=text, show_alert=show_alert)
		return True
	except Exception as e:
		debug(f"Could not answer callback {callback_id}: {e}")
		return False


def _host_did_not_answer(call, spec, host_id, why):
	"""Says a button's host did not answer, the message kept to try again."""
	allow_again(call)
	if not spec.answer_immediately:
		answer_callback_quietly(call.id)
	host_is_silent(host_id, why)


def _container_is_gone(call, spec, chat_id, message_id, shown_name, host_id):
	"""
	Says a button's container no longer exists or, without its name, that the
	button is no longer good: which one it was is not known, and it was said
	not to exist, by five characters of its id, with it running.

	A message that stays after its presses —a list of updates, an /info—
	stays here too, and the answer goes on the button: the list still holds
	the rest of its containers, and the one gone is left out when it is
	confirmed. Deleting it took them all away, and left the press without
	an answer. Any other message goes, as it always did.
	"""
	text = f'{host_label(host_id)}{get_text("container_does_not_exist", shown_name)}' if shown_name else get_text("error_invalid_selection")
	if spec.keeps_message and not spec.answer_immediately:
		answer_callback_quietly(call.id, text=_fit_alert(alert_text(text)), show_alert=True)
		return
	if spec.keeps_message:
		dead_end(text)
		return
	if start_origin(chat_id, message_id) and load_multi_action(chat_id, message_id):
		close_multi_action_menu(chat_id, message_id)
	else:
		leave_message(message_id, chat_id)
	dead_end(text)


@bot.callback_query_handler(func=lambda mensaje: True)
@with_reply_context
def button_controller(call):
	"""
	Dispatches a button press to its registered handler.

	Everything specific to a callback now lives with the callback, so this does
	only what is common to all of them: check the caller, resolve the
	arguments, and decide whether the message survives the press.
	"""
	try:
		# Not `id`: a message too old for Telegram to hand over has none.
		messageId = call.message.message_id
		chatId = call.message.chat.id
		userId = call.from_user.id

		if not is_admin(userId):
			tell_not_admin(userId, call.from_user.username)
			answer_callback_quietly(call.id, text="❌")
			return
		# Only where commands are taken too. No message with buttons is sent
		# anywhere else, but one left behind is enough: in a group TELEGRAM_GROUP
		# used to be, its buttons still worked, and answered there.
		if not is_allowed_origin(call.message.chat, userId):
			debug(f"Button ignored: chat {chatId} is neither an administrator private chat nor TELEGRAM_GROUP")
			answer_callback_quietly(call.id, text="❌")
			return

		spec, args = callback_registry.parse(call.data)
		note_pressed_message(call.message, call.data)
		note_press(chatId, messageId, call.data)
		# The one that needs to know what was being asked, to go back to it.
		if spec.name != "cancelTextInput":
			drop_typed_questions(userId, messageId, chatId)
		# The registered name, never the arguments: those name containers.
		count_usage(f"btn_{spec.name}")
		repeated = pressed_already(call, each_user=spec.keeps_message)
		ctx = callback_registry.Context(
			call=call, comando=spec.name, messageId=messageId, chatId=chatId, userId=userId,
			repeated=repeated, **args)

		# Answered before running so Telegram stops showing its spinner. The
		# update toggles answer themselves instead, with their own feedback.
		#
		# Failing to answer must not abort the press: the answer is cosmetic,
		# the action is not. A momentary blip talking to Telegram used to turn
		# a button into "error processing request" with nothing having run.
		if spec.answer_immediately:
			answer_callback_quietly(call.id)

		# Which host this press is about. A container reference says so
		# directly; a project hash resolves to one; everything else means the
		# host the bot runs on.
		ctx.hostId = host_registry.local_host_id()

		# A callback that names a container carries a reference to it.
		if ctx.containerId:
			ctx.hostId = ref_host(ctx.containerId)
			if not ctx.containerName:
				ctx.containerName = load_container_name(chatId, messageId, ctx.containerId)
			if not ctx.containerName:
				# An update list outlives the names saved with it, which go
				# a week after they were written: the list still says them.
				ctx.containerName = listed_update_name(chatId, messageId, ctx.containerId)
			if not ctx.containerName and spec.finds_container:
				drawn_at = call.message.edit_date or call.message.date
				if not drawn_at and spec.name == "open":
					# One too old for Telegram to say anything of it. Opening
					# does no harm: another with the same five characters
					# would say which one it is.
					drawn_at = time.time()
				ctx.containerName, silent = name_by_reference(ctx.containerId, drawn_at)
				if silent is not None:
					# The host did not answer, which says nothing about the
					# container: said so, and the message kept to try again.
					# Taken for a container that does not exist, it got its
					# id in place of a name, and its message deleted.
					_host_did_not_answer(call, spec, ctx.hostId, silent)
					return
				if not ctx.containerName:
					# Recreated since: a notice says itself which one it was. The
					# ones of every start and stop keep nothing else of theirs,
					# or a job run each minute left a file for each. Not a
					# screen, that closes: some name the service, which can be
					# the name of another container. See link_text.
					pressed = getattr(_reply_context, "pressed", None) or {}
					if not any(data == "cerrar" for row in pressed.get("rows") or [] for _text, data, *_ in row):
						ctx.containerName = buttons.link_text(pressed.get("text"), call.data)
				if not ctx.containerName:
					_container_is_gone(call, spec, chatId, messageId, None, ctx.hostId)
					debug(f"Container {ctx.containerId} not found in cache or Docker")
					return

		# Notifications for containers that were later recreated (e.g. via compose)
		# keep a stale short id in their callback_data. If we know the name, resolve
		# it back to the current id so the operation targets the live container
		# instead of failing with "container does not exist".
		#
		# Looked up on the reference's own host and nowhere else. Searching
		# every host could land the action on a container of the same name on
		# a different machine, which is the one mistake here that would be both
		# silent and destructive.
		if ctx.containerId and ctx.containerName and not spec.project_arg and spec.finds_container:
			current_id, silent = locate_container_on_host(ctx.hostId, ctx.containerName)
			if current_id:
				if current_id != ref_id(ctx.containerId):
					debug(f"Resolved stale id {ctx.containerId} to {current_id} via name {ctx.containerName} on {ctx.hostId}")
				ctx.containerId = make_ref(ctx.hostId, current_id)
			elif silent is not None:
				# The host did not answer, which says nothing about the container.
				# Saying it did not exist, and deleting the message —the list of
				# updates, the only way back into them— was wrong on both counts.
				_host_did_not_answer(call, spec, ctx.hostId, silent)
				return
			else:
				# Not looked for again by its id: the reference carries five
				# characters of it, which a container created since can share,
				# and the action —a stop, a delete— would land on that one.
				_container_is_gone(call, spec, chatId, messageId, ctx.containerName, ctx.hostId)
				debug(f"Container {ctx.containerName} (stale {ctx.containerId}) not found on {ctx.hostId}")
				return

		# For project-scoped callbacks the argument carries a short hash of the
		# project name, to stay under Telegram's 64-byte callback_data limit.
		# The hash resolves to the host as well, because two machines can run a
		# project of the same name.
		if spec.project_arg and ctx.containerName:
			resolved_host, resolved_name = resolve_project_hash(ctx.containerName)
			if not resolved_name:
				allow_again(call)
				# Not its hash, which is all that is known of it by now.
				dead_end(get_text("error_invalid_selection"))
				debug(f"Unknown project hash: {ctx.containerName}")
				return
			ctx.hostId = resolved_host
			ctx.containerName = resolved_name

		# A /run, /stop or /restart menu left open for multi-selection: the message
		# survives this press and its keyboard is rebuilt once the action is done
		ctx.multiAction = load_multi_action(chatId, messageId) if spec.multi_action else None

		# A message that is left is painted over, not gone: a second tap, sent
		# before the app showed the change, would act again on top of the
		# answer to the first.
		repeated, too_soon = ctx.repeated and spec.once, pressed_too_soon(call)
		if repeated or too_soon:
			debug(f"Button {spec.name} ignored: its message had moved on")
			if not repeated:
				# It has not been done: the next is not a repeated one.
				allow_again(call)
			if not spec.answer_immediately:
				answer_callback_quietly(call.id)
			return

		debug(f"BUTTON: {spec.name} | USER: {userId} | CHAT: {chatId}")
	except Exception as e:
		error(f"Error initializing callback: [{str(e)}]")
		answer_callback_quietly(call.id, text=get_text("error_callback_processing"), show_alert=True)
		return

	try:
		# Unless the handler repaints it, the message the press came from is
		# replaced by whatever the handler opens, which is painted on it.
		if not spec.keeps_message and not ctx.multiAction:
			leave_screen(chatId, messageId)

		spec.handler(ctx)
	except host_registry.HostUnavailable as e:
		_host_did_not_answer(call, spec, e.host_id, e.reason)
	except Exception as e:
		error(f"Error executing callback [{spec.name}]: [{str(e)}]")
		try:
			dead_end(failure_text("error_callback_processing"))
		except:
			pass

def forwarded_channel(message):
	"""The channel a message was forwarded from, or None."""
	origin = getattr(message, "forward_origin", None)
	return origin.chat.id if isinstance(origin, telebot.types.MessageOriginChannel) and origin.chat else None

def _asked_for_channel(user_id, chat_id):
	"""Whether what is asked of this user there is which channel the notifications go to."""
	pending = answerable(load_text_input_state(user_id), chat_id)
	return bool(pending) and pending.get("field") == "notification_channel"

@bot.message_handler(func=lambda message: bool(forwarded_channel(message)) and _asked_for_channel(getattr(message.from_user, "id", None), message.chat.id),
					content_types=[kind for kind in telebot.util.content_type_media if kind != "text"])
@with_reply_context
def handle_forwarded_media(message):
	"""A photo, a file… forwarded from the channel that was asked for: any message of it will do."""
	handle_text(message)

@bot.message_handler(func=lambda message: True)
@with_reply_context
def handle_text(message):
	userId = message.from_user.id
	username = message.from_user.username
	message_thread_id = topic_of(message)

	if not is_allowed_origin(message.chat, userId):
		debug(f"Message ignored: chat {message.chat.id} is neither an administrator private chat nor TELEGRAM_GROUP")
		return

	# The topic filter only applies to groups: a private chat with the bot has no
	# topics, so messages sent there must always be accepted
	if message.chat.type != "private" and message_thread_id != TELEGRAM_THREAD and (not message.reply_to_message or message.reply_to_message.from_user.id != bot_identity().id):
		return

	# Loose text gets no answer from the bot unless it comes from an
	# administrator: in the group that is every member's every message, and
	# from anyone at all in private, each answer queued with the notifications.
	if not is_admin(userId):
		debug(f"Message from {userId} ({username}) ignored: not an administrator")
		return

	chat_id = message.chat.id
	forwarded = forwarded_channel(message)
	if forwarded and _asked_for_channel(userId, chat_id):
		# As if its id had been typed.
		message.text = str(forwarded)
	# Imported here and not at the top: schedules builds on this module.
	import schedules
	# With more than one question left open, it answers the last one asked.
	pending, pending_port_check, pending_input = last_asked(
		answerable(load_command_request_state(userId), chat_id), answerable(load_port_check_request_state(userId), chat_id),
		answerable(load_text_input_state(userId), chat_id), answerable(schedules.typed_state(userId), chat_id))[:3]

	if pending:
		command_text = message.text.strip()
		containerId = pending.get("containerId")
		containerName = pending.get("containerName")
		deleteMessage = pending.get("deleteMessage")
		# The confirmation keeps the way back to /start the question had.
		hand_over_start_menu(chat_id, start_origin(chat_id, deleteMessage))
		delete_message(deleteMessage, chat_id)
		delete_message(message.message_id, message.chat.id)
		clear_command_request_state(userId)
		confirm_execute_command(containerId, containerName, command_text)
	elif pending_port_check:
		port_text = message.text.strip()
		deleteMessage = pending_port_check.get("deleteMessage")
		delete_message(deleteMessage, chat_id)
		delete_message(message.message_id, message.chat.id)
		clear_port_check_request_state(userId)

		# Whatever the answer, back to the ports of the host it was about.
		ports = f"portsHost|{pending_port_check.get('host') or host_registry.local_host_id()}"
		port_number = int(port_text) if port_text.isdecimal() else 0
		if not 1 <= port_number <= 65535:
			ask_port_to_check(userId, pending_port_check.get("host"), get_text("ports_invalid_number"))
			return
		# The host the question was asked about, not whichever one the bot
		# happens to run on.
		_is_available, result_message, taken_by = check_specific_port(port_number, pending_port_check.get("host"))
		sent = dead_end(result_message, back=ports)
		if sent:
			# Where the name of the one that has it comes back to.
			note_trail(sent, [["ports", ports.split("|")[1]]])
			save_container_refs(sent.chat.id, sent.message_id, taken_by)
	elif pending_input:
		raw_value = message.text.strip()
		field = pending_input.get("field")
		delete_message(pending_input.get("deleteMessage"), chat_id)
		delete_message(message.message_id, message.chat.id)
		clear_text_input_state(userId)
		hand_over_start_menu(message.chat.id, pending_input.get("origin"))
		if field == "mute_minutes":
			COMMAND_ACTIONS["/mute"](user_id=userId, chat_id=message.chat.id, argument=raw_value)
		elif field.startswith("host_url:"):
			receive_host_url(userId, field.split(":", 1)[1], raw_value)
		else:
			said, _stored = apply_settings_text_value(field, raw_value)
			send_settings_menu(prefix=said, screen=pending_input.get("back_to") or "main")
	else:
		schedules.handle_text(userId, message)

def _execute_container_action(action, containerId, containerName, from_schedule=False):
	"""
	Generic function to execute container actions (run, stop, restart).

	Args:
		action: Action name ('run', 'stop', 'restart')
		containerId: Container ID
		containerName: Container name
		from_schedule: Whether called from schedule

	Returns:
		None on success, or the error message that was already sent to the user
	"""
	# Method names rather than bound methods: a bound method carries the host
	# it was taken from, so the map would always act on the local one.
	action_map = {
		'run': {'debug': 'run', 'message_key': 'starting', 'done_key': 'started_container', 'method': 'start_container'},
		'stop': {'debug': 'stop', 'message_key': 'stopping', 'done_key': 'stopped_container', 'method': 'stop_container'},
		'restart': {'debug': 'restart', 'message_key': 'restarting', 'done_key': 'restarted_container', 'method': 'restart_container'},
	}

	config = action_map.get(action)
	if not config:
		error(f"Unknown action: {action}")
		return f"Unknown action: {action}"

	debug(f"Running command: {config['debug']} for container {containerName}")
	label = host_label(ref_host(containerId))
	with sounding(False):
		x = send_message(message=f"{label}{get_text(config['message_key'], containerName)}")
	try:
		owner = manager_for(containerId)
	except host_registry.HostUnavailable as e:
		message = host_unusable(ref_host(containerId), e.reason)
		replace_message(x, message, failed=True)
		return message
	if not from_schedule:
		action_lines.put(owner.host_id, containerName, x, restart=action == 'restart')
	result = getattr(owner, config['method'])(
		container_id=ref_id(containerId), container_name=containerName, from_schedule=from_schedule)
	if result:
		# The methods build their errors without a host, having only the short
		# id: this is where the host is known, so it is where it gets said.
		# Unless what happened is on that line already: then below it.
		waiting = from_schedule or action_lines.withdraw(owner.host_id, containerName, x)
		# Refusing to touch the bot itself is an answer, not a failure.
		replace_message(x if waiting else None, f"{label}{result}", failed=result != get_text("error_can_not_do_that"))
	elif x and from_schedule:
		# Each run leaves a message of its own, with its time, also Run now's.
		leave_message(x.message_id, x.chat.id)
	elif x:
		action_lines.expire(owner.host_id, containerName, x,
							done=f"{host_label(owner.host_id)}{get_text(config['done_key'], containerName)}")
	return result

def run(containerId, containerName, from_schedule=False):
	return _execute_container_action('run', containerId, containerName, from_schedule)

def stop(containerId, containerName, from_schedule=False):
	return _execute_container_action('stop', containerId, containerName, from_schedule)

def restart(containerId, containerName, from_schedule=False):
	return _execute_container_action('restart', containerId, containerName, from_schedule)

def without_the_bot(host_id, containers):
	"""
	A project's containers split into the rest and the bot's own.

	Stopping, restarting or deleting a whole project went through every
	container in it, the bot included: a restart stopped the bot halfway and
	never came back to start the services it had already stopped, and a delete
	removed it. Picked alone, the bot is already refused; in a project it is
	left out and the admin is told.
	"""
	rest, own = [], []
	for container in containers:
		(own if is_own_container(host_id, container.id, container.name) else rest).append(container)
	return rest, own


def _tell_bot_skipped(host_id, own):
	for container in own:
		send_message(message=f'{host_label(host_id)}{get_text("project_bot_skipped", html.escape(container.name))}')


def _start_progress(message):
	"""Says something is being done, and returns that with what was last in its chat then, for _finish_progress."""
	progress = send_message(message=message)
	return progress, last_sent(progress.chat.id) if progress else None


def _finish_progress(started, message):
	"""
	Paints how it went over the line saying it was being done. When something
	has gone below that one since —a line per service, or the notice of each
	container— the result goes at the end, after what it sums up.
	"""
	progress, last = started
	if progress and last_sent(progress.chat.id) != last:
		delete_message(progress.message_id, progress.chat.id, left=message)
		progress = None
	return replace_message(progress, message)


def with_failures(text):
	"""The heading of something that did not go well for all of what it was asked for: without the tick that says it did."""
	return text.replace("✅", "⚠️", 1)


def project_result(key, project_name, failed, total, *args, host_id=None):
	"""
	How an action on a whole project went. `failed` are the services it did not
	work for, which it used to keep quiet about. With `host_id`, for a project
	that is still there, its name opens what is known of it.
	"""
	project = (buttons.link(project_name, f"openProject|{register_project_hash(project_name, host_id)}") if host_id
				else html.escape(str(project_name)))
	if failed and len(failed) >= total:
		return get_text("project_all_failed", project)
	text = get_text(key, project, *args)
	if failed:
		text = with_failures(text) + get_text("project_except", ", ".join(f"<b>{html.escape(str(name))}</b>" for name in failed))
	return text


def _execute_compose_project_action(action, project_name, show_extended=True, host_id=None):
	"""
	Generic function to execute compose project actions (run, stop, restart).

	Args:
		action: Action name ('run', 'stop', 'restart')
		project_name: Project name
		show_extended: Whether to show extended messages

	Returns:
		The names of the containers it worked for
	"""
	debug(f"Running command: {action}_compose_project for project {project_name}")

	host_id = host_id or host_registry.local_host_id()
	# Every message this sends is about one machine's project, and a project
	# name says nothing about which: two hosts can run the same stack.
	label = host_label(host_id)

	project_info = project_on(host_id, project_name)
	if not project_info:
		dead_end(f'{label}{get_text("error_project_not_found", html.escape(str(project_name)))}')
		return []

	# By their dependencies, and without what a `docker compose run` left
	# behind: Compose does not take it for part of the project either, and
	# starting one again would repeat whatever it was run for.
	sorted_containers = manager(host_id).compose_manager.sort_containers_by_dependencies(
		[container for container in project_info.containers if not ComposeDetector.is_one_off(container)])
	own = []
	if action in ('restart', 'stop'):
		sorted_containers, own = without_the_bot(host_id, sorted_containers)
	shown = {container.id: name for name, container in project_containers_in_order(project_info)}

	# What it did not work for, in order, and the containers it did.
	failed = {}
	worked = {container.name for container in sorted_containers}

	# Per-action configuration
	if action == 'restart':
		progress = _start_progress(f'{label}{get_text("restarting_project", html.escape(str(project_name)))}')
		# The ones running are told as restarted, each when it is back; the
		# rest only start, and the monitor says so.
		restarts = {container.id: own_restarts.begin(host_id, container.name) for container in sorted_containers
					if container.status in ("running", "restarting", "paused")}

		def tell(container, went_well):
			restart = restarts.pop(container.id, None)
			if restart:
				tell_restart(restart, container_ref(host_id, container), container.name, container.labels, went_well)

		# Stop containers in reverse order
		for container in reversed(sorted_containers):
			service_name = shown[container.id]
			if store.get("bot.extended_messages") and show_extended:
				send_message(message=f'{label}{get_text("stopping_service", html.escape(str(service_name)))}')
			try:
				stop_container(container)
			except Exception as e:
				error(f"Error stopping {service_name}: {e}")
				failed[service_name] = True
				worked.discard(container.name)
				if show_extended:
					send_failure(with_log(f'{host_label(host_id)}{get_text("error_stopping_service", html.escape(str(service_name)))}'))
				tell(container, went_well=False)
		# Start containers in the correct order
		for container in sorted_containers:
			service_name = shown[container.id]
			if store.get("bot.extended_messages") and show_extended:
				send_message(message=f'{label}{get_text("starting_service", html.escape(str(service_name)))}')
			try:
				container.start()
				tell(container, went_well=True)
			except Exception as e:
				error(f"Error starting {service_name}: {e}")
				failed[service_name] = True
				worked.discard(container.name)
				if show_extended:
					send_failure(with_log(f'{host_label(host_id)}{get_text("error_starting_service", html.escape(str(service_name)))}'))
				tell(container, went_well=False)
		_finish_progress(progress, f'{host_label(host_id)}{project_result("project_restarted_success", project_name, failed, len(sorted_containers), host_id=host_id)}')
		_tell_bot_skipped(host_id, own)

	elif action == 'run':
		progress = _start_progress(f'{label}{get_text("starting_project", html.escape(str(project_name)))}')
		# Start containers in the correct order
		for container in sorted_containers:
			service_name = shown[container.id]
			if store.get("bot.extended_messages") and show_extended:
				send_message(message=f'{label}{get_text("starting_service", html.escape(str(service_name)))}')
			try:
				if container.status == "paused":
					container.unpause()
					tell_in_place(container_ref(host_id, container), container.name, container.labels, "resumed_container")
				else:
					container.start()
			except Exception as e:
				error(f"Error starting {service_name}: {e}")
				failed[service_name] = True
				worked.discard(container.name)
				if show_extended:
					send_failure(with_log(f'{host_label(host_id)}{get_text("error_starting_service", html.escape(str(service_name)))}'))
		_finish_progress(progress, f'{host_label(host_id)}{project_result("project_started_success", project_name, failed, len(sorted_containers), host_id=host_id)}')

	elif action == 'stop':
		progress = _start_progress(f'{label}{get_text("stopping_project", html.escape(str(project_name)))}')
		# Stop containers in reverse order
		for container in reversed(sorted_containers):
			service_name = shown[container.id]
			if store.get("bot.extended_messages") and show_extended:
				send_message(message=f'{label}{get_text("stopping_service", html.escape(str(service_name)))}')
			try:
				stop_container(container)
				if container.status == "restarting":
					event_monitors.forget_loop(host_id, container.name)
			except Exception as e:
				error(f"Error stopping {service_name}: {e}")
				failed[service_name] = True
				worked.discard(container.name)
				if show_extended:
					send_failure(with_log(f'{host_label(host_id)}{get_text("error_stopping_service", html.escape(str(service_name)))}'))
		_finish_progress(progress, f'{host_label(host_id)}{project_result("project_stopped_success", project_name, failed, len(sorted_containers), host_id=host_id)}')
		_tell_bot_skipped(host_id, own)
	return sorted(worked)

def restart_compose_project(project_name, host_id=None):
	"""Restarts a complete Docker Compose project respecting dependency order."""
	return _execute_compose_project_action('restart', project_name, host_id=host_id)

def _container_has_healthcheck(container):
	"""True if `container` has a non-NONE healthcheck configured."""
	try:
		container.reload()
	except Exception:
		return False
	hc = (container.attrs.get('Config') or {}).get('Healthcheck') or {}
	test = hc.get('Test')
	return bool(test) and test != ['NONE']


def _wait_for_container_healthy(container, timeout_seconds=180):
	"""
	Polls the container until its healthcheck reports 'healthy'.
	Returns True if healthy before the deadline, False otherwise (timeout,
	container gone, or no healthcheck status reported).
	"""
	deadline = time.time() + timeout_seconds
	while time.time() < deadline:
		try:
			container.reload()
		except Exception:
			return False
		state = container.attrs.get('State') or {}
		health = state.get('Health') or {}
		status = health.get('Status')
		if status is None:
			return False
		if status == 'healthy':
			return True
		time.sleep(1)
	return False


def _wait_for_container_exit_success(container, timeout_seconds=180):
	"""
	Polls the container until it exits and returns True if ExitCode == 0,
	False on timeout, non-zero exit, or container gone.
	"""
	deadline = time.time() + timeout_seconds
	while time.time() < deadline:
		try:
			container.reload()
		except Exception:
			return False
		state = container.attrs.get('State') or {}
		if state.get('Status') == 'exited':
			return state.get('ExitCode') == 0
		time.sleep(1)
	return False


_NAMESPACE_HOSTCONFIG_FIELDS = (
	('NetworkMode', 'network_mode'),
	('IpcMode', 'ipc_mode'),
	('PidMode', 'pid_mode'),
	('UTSMode', 'uts_mode'),
)


def _compute_namespace_overrides(dep_container, old_parent_id, new_parent_id, start=True):
	"""
	Inspects a dependent container's HostConfig and returns a dict of config
	overrides (in extract_container_config keys) to rewrite any namespace
	field that points at `container:<old_parent_id>` to point at
	`container:<new_parent_id>` instead. Returns {} when no rewrite is needed.
	"""
	if not old_parent_id or not new_parent_id:
		return {}
	try:
		dep_container.reload()
	except Exception as e:
		debug(f"Could not reload {dep_container.name} to inspect HostConfig for namespace overrides: {e}")
	host_config = dep_container.attrs.get('HostConfig') or {}
	old_refs = {f"container:{old_parent_id}", f"container:{old_parent_id[:12]}"}
	new_ref = f"container:{new_parent_id}"
	overrides = {}
	for hc_field, cfg_key in _NAMESPACE_HOSTCONFIG_FIELDS:
		val = host_config.get(hc_field) or ''
		if val in old_refs:
			overrides[cfg_key] = new_ref
	# Dependents sharing a namespace with the (now-replaced) parent typically
	# exit when the parent is removed. Force the recreation to start the new
	# container regardless of the current (exited) status, mirroring the
	# stop+start behaviour applied to non-namespace dependents.
	if overrides:
		overrides['is_running'] = start
	return overrides


# Dependents being stopped and started again after an update, which the
# shutdown waits for as it does for the update itself.
_dependents_restarting = 0
_dependents_lock = threading.Lock()


def dependents_in_progress():
	with _dependents_lock:
		return _dependents_restarting


def _counted_as_dependents_work(function):
	"""Marks a function whose work the shutdown has to wait for."""
	@functools.wraps(function)
	def wrapper(*args, **kwargs):
		global _dependents_restarting
		with _dependents_lock:
			_dependents_restarting += 1
		try:
			return function(*args, **kwargs)
		finally:
			with _dependents_lock:
				_dependents_restarting -= 1
	return wrapper


@_counted_as_dependents_work
def restart_dependents_after_update(project_name, updated_service_name, new_parent_container=None, old_parent_id=None, send_fn=None, host_id=None, hold_events=False, running_before=None):
	"""
	Restarts only the services that depend (directly or transitively) on the
	updated service. Services unrelated to the updated one are left untouched.
	The updated container itself is NOT restarted again (it was already
	recreated and started by perform_update).

	When at least one dependent declared `condition: service_healthy` (or
	`service_completed_successfully`) on the updated service in its compose
	file, we honor that condition by waiting on `new_parent_container` before
	starting the dependents back up. Falls back to immediate start when no
	such condition is declared, or when the parent has no healthcheck.

	When a dependent's `HostConfig.NetworkMode` / `IpcMode` / `PidMode` /
	`UTSMode` points at the old parent container id (e.g. compose's
	`network_mode: "service:<parent>"`), a simple stop+start cannot
	re-attach the dead namespace. Those dependents are instead recreated
	in-place via `recreate_with_overrides` so their HostConfig is rewritten
	to reference the new parent id.

	Args:
		project_name: Compose project name
		updated_service_name: Service name of the container that was just updated
		new_parent_container: The freshly recreated container for the updated
			service, used to wait on its healthcheck. Optional.
		old_parent_id: The container id of the parent BEFORE the update, used
			to detect dependents whose HostConfig still references the dead id.
			Optional; when None, namespace recreation is skipped.
		send_fn: Function used to send user-facing messages. Receives the message
			text as its only argument. If None, defaults to send_message (admin chat).
		hold_events: When True, the dependents' start/stop events are not
			announced either — an update batch reports everything in one
			summary, and they would be most of the noise it is avoiding.
	"""
	if send_fn is None:
		send_fn = lambda msg: send_message(message=msg)

	debug(f"Restarting dependents of service {updated_service_name} in project {project_name}")

	# Get project information, on the host the updated container lives on
	owner = manager(host_id or host_registry.local_host_id())
	project_info = owner.get_project_info(project_name)
	if not project_info:
		send_fn(get_text("error_project_not_found", html.escape(str(project_name))))
		return

	# Get only the transitive dependents of the updated service
	dependents = owner.compose_manager.get_transitive_dependents(
		project_info.containers, updated_service_name
	)

	# Never the bot itself: stopping it to start it again is the bot ending
	# its own process halfway through, and nobody is left to do the start —
	# `unless-stopped` does not bring back a container stopped on purpose.
	# The docker-socket-proxy it depends on is exactly this case. It needs no
	# restart either way: it reconnects to the proxy on its own.
	dependents = [c for c in dependents if not is_own_container(owner.host_id, c.id, c.name)
					and not might_be_the_bot(owner.host_id, container_image(c))]

	if not dependents:
		debug(f"No dependents found for service {updated_service_name}, nothing to restart")
		return

	if not hold_events:
		_restart_dependents(owner, dependents, updated_service_name, new_parent_container, old_parent_id, send_fn, running_before)
		return
	# The ones recreated for sharing the parent's namespace go through the
	# same rename to _old as an update does.
	names = [c.name for c in dependents] + [f"{c.name}_old" for c in dependents]
	hold_container_events(owner.host_id, names)
	try:
		_restart_dependents(owner, dependents, updated_service_name, new_parent_container, old_parent_id, send_fn, running_before)
	finally:
		release_container_events(owner.host_id, names)


def _restart_dependents(owner, dependents, updated_service_name, new_parent_container, old_parent_id, send_fn, running_before=None):
	"""
	The body of restart_dependents_after_update, once the dependents are known.

	`running_before` is the set of ids that were running before the update;
	None when that could not be read, and then every dependent counts as
	running, as it always did. A dependent the user had stopped used to be
	started along with the rest: it is left as it was now, except that one
	sharing the parent's namespace is still recreated to point at the new
	parent — stopped — so that starting it later does not fail.
	"""
	def was_running(container):
		return running_before is None or container.id in running_before

	new_parent_id = new_parent_container.id if new_parent_container is not None else None
	namespace_overrides = {}
	for container in dependents:
		overrides = _compute_namespace_overrides(container, old_parent_id, new_parent_id,
												start=was_running(container))
		if overrides:
			namespace_overrides[container.id] = overrides
	dependents = [c for c in dependents if was_running(c) or c.id in namespace_overrides]
	if not dependents:
		return
	dependent_count = len(dependents)
	# Stopped and started as the update did its own, without giving up after
	# thirty seconds on a slow disk: one that did was left stopped.
	update_client = owner.update_client()
	dependents = [through(update_client, c) for c in dependents]

	# Prefer the parent's container name (what shows up in `docker ps`) over
	# the compose service name when addressing the user; keep the service
	# name in debug logs for compose-level traceability.
	parent_display_name = new_parent_container.name if new_parent_container is not None else updated_service_name

	# Initial message
	send_fn(get_text("restarting_dependent_services", parent_display_name, dependent_count))

	# Which dependents need full recreation because they share a namespace
	# with the (now-replaced) parent container id was worked out above. Those
	# are NOT stopped here; recreate_with_overrides handles their lifecycle.

	# Stop dependents in reverse order (deepest dependents first), skipping
	# those that will be fully recreated. Per-service stop progress is logged
	# only in debug; the Telegram user gets a single summary at the end (and
	# explicit error messages if a stop fails).
	for container in reversed(dependents):
		if container.id in namespace_overrides:
			continue
		service_name = container.labels.get('com.docker.compose.service', container.name)
		try:
			stop_container(container)
		except Exception as e:
			error(f"Error stopping {service_name}: {e}")
			if store.get("bot.extended_messages"):
				send_failure(failure_text("error_stopping_service", container.name), send_fn)

	# Honor depends_on conditions before restarting: if any dependent declared
	# `service_healthy` / `service_completed_successfully` on the updated
	# service, wait for the new parent to satisfy it.
	needs_healthy = False
	needs_completed = False
	for container in dependents:
		cond = owner.compose_manager.get_dependency_condition(container, updated_service_name)
		if cond == 'service_healthy':
			needs_healthy = True
		elif cond == 'service_completed_successfully':
			needs_completed = True

	if new_parent_container is not None and (needs_healthy or needs_completed):
		if needs_healthy:
			if _container_has_healthcheck(new_parent_container):
				debug(f"Waiting for {updated_service_name} to become healthy before starting dependents")
				if store.get("bot.extended_messages"):
					send_fn(get_text("waiting_for_healthy", parent_display_name))
				t0 = time.time()
				ok = _wait_for_container_healthy(new_parent_container, timeout_seconds=180)
				if ok:
					debug(f"{updated_service_name} became healthy after {time.time()-t0:.1f}s")
					if store.get("bot.extended_messages"):
						send_fn(get_text("healthy_ready", parent_display_name))
				else:
					debug(f"Timed out waiting for {updated_service_name} to be healthy; starting dependents anyway")
			else:
				debug(f"{updated_service_name} declared as service_healthy dependency but has no healthcheck; not waiting")
		if needs_completed:
			# A one-shot job — a migration, an init — has exited, so its update
			# leaves it created and not started, the way it was found. Waiting
			# for that to exit waited the full three minutes with the
			# dependents down, and the job never ran on its new image. Running
			# it is what `service_completed_successfully` asks for.
			try:
				new_parent_container.reload()
				if new_parent_container.status in ("created", "exited"):
					debug(f"Running {updated_service_name} so its dependents can wait for it to complete")
					new_parent_container.start()
			except Exception as e:
				debug(f"Could not start {updated_service_name} before its dependents: {e}")
			debug(f"Waiting for {updated_service_name} to exit successfully before starting dependents")
			if not _wait_for_container_exit_success(new_parent_container, timeout_seconds=180):
				debug(f"{updated_service_name} did not complete successfully; starting its dependents anyway")

	# Start dependents in dependency order. Dependents whose namespace
	# references the old parent id are recreated in-place (rewriting the
	# reference) instead of merely started, since starting a container with
	# a stale `container:<id>` namespace fails. Per-service start progress is
	# logged only in debug; recreation IS announced (it's an unusual event)
	# and errors are reported in both paths.
	failed = []
	for container in dependents:
		service_name = container.labels.get('com.docker.compose.service', container.name)
		overrides = namespace_overrides.get(container.id)
		if overrides:
			debug(f"Recreating {service_name} to rewrite namespace -> new parent {updated_service_name} (id={new_parent_id[:12]}); overrides={list(overrides.keys())}")
			if store.get("bot.extended_messages"):
				send_fn(get_text("recreating_namespace_dependent", container.name))
			if owner.recreate_with_overrides(container.id, container.name, overrides) != get_text("updated_container", container.name):
				failed.append(container.name)
				if store.get("bot.extended_messages"):
					send_failure(failure_text("error_recreating_namespace_dependent", container.name), send_fn)
			continue
		try:
			container.start()
		except Exception as e:
			error(f"Error starting {service_name}: {e}")
			failed.append(container.name)
			if store.get("bot.extended_messages"):
				send_failure(failure_text("error_starting_service", container.name), send_fn)

	done = get_text("dependent_services_restarted_success", parent_display_name, dependent_count)
	if failed:
		# Told even by an update that keeps its steps to itself: they are down.
		update_notify(owner.host_id, get_reply_chat_id())(with_failures(done) + get_text(
			"project_except", ", ".join(f"<b>{html.escape(name)}</b>" for name in failed)))
		return
	send_fn(done)


# The images updates leave behind, as (host_id, image id), while an update or
# a batch of them is under way. See old_images_deleted_afterwards.
_old_images = contextvars.ContextVar("old_images", default=None)


@contextlib.contextmanager
def old_images_deleted_afterwards():
	"""
	Holds back the deletion of the images updated containers ran until what
	runs inside is over, and then deletes them in the background.

	Deleted at the end of each update, the image held the batch up: on a slow
	disk Docker takes more than the client's thirty seconds to delete one,
	the client gave up, and the daemon, still busy with it, kept the next
	request hanging for thirty more. A minute lost between one container and
	the next, and an image that may or may not have gone.

	Nested, the outermost wins: a batch deletes them once it is over, not
	after each of its updates. Which also deletes once an image two of its
	containers ran, the first deletion of which failed while the other still
	used it.
	"""
	if _old_images.get() is not None:
		yield
		return
	pending = []
	token = _old_images.set(pending)
	try:
		yield
	finally:
		_old_images.reset(token)
		if pending:
			delete_old_images(pending)


def delete_old_image_later(host_id, image_id):
	"""
	Leaves the image an updated container ran to be deleted when the update
	or batch under way is over, or right away, in the background, with none.
	"""
	pending = _old_images.get()
	if pending is None:
		delete_old_images([(host_id, image_id)])
	elif (host_id, image_id) not in pending:
		pending.append((host_id, image_id))


def delete_old_images(images):
	"""Deletes the (host_id, image id) given in a thread of its own, one after another."""
	if images:
		threading.Thread(target=_delete_old_images, args=(list(images),), name="old-images", daemon=True).start()


def _delete_old_images(images):
	"""
	The body of delete_old_images. Through each host's slow client, the one the
	prunes use: nothing waits on this any more, and with the working client a
	deletion that took longer than thirty seconds was logged as failed while
	Docker could still be at it. Whatever goes wrong stays in the log — an
	image left behind is what /prune is for.

	Meanwhile Docker answers no other question about images on that host,
	whichever image it is about: measured on a disk slowed down to 50 IOPS,
	an `image inspect` of an unrelated one waited the whole two minutes the
	deletion took. An update started then is not hurt by it: its steps go
	through the update client, which waits that long. Only the reads with
	the working client give up after thirty seconds, and they fail safe —
	"not up to date", a version left unsaid, a check to repeat.
	"""
	for host_id, image_id in images:
		short = image_id.replace("sha256:", "")[:CONTAINER_ID_LENGTH]
		try:
			try:
				client = host_registry.slow_client(host_id)
			except host_registry.HostUnavailable:
				client = manager(host_id).client
			debug(f"[DELETE_IMAGE] Removing old image {short}")
			started = time.monotonic()
			client.images.remove(image_id)
			debug(f"[DELETE_IMAGE] ✅ Old image {short} deleted in {time.monotonic() - started:.0f}s")
		except docker.errors.ImageNotFound:
			debug(f"[DELETE_IMAGE] Old image {short} was already gone")
		except Exception as e:
			debug(f"[DELETE_IMAGE] Warning: Could not delete old image {short}: {e}")


@old_images_deleted_afterwards()
def perform_container_update(container_id, container_name, tag=None, send_fn=None, hold_events=False):
	"""
	Single entry point for container updates. Wraps the full flow:
	  1. Capture Compose project/service info BEFORE the update (container is recreated).
	  2. Send the "updating" progress message via send_fn.
	  3. Delegate the actual update to the container's own manager.
	  4. Send the final result message via send_fn.
	  5. If the container belongs to a Compose project, restart only the services
	     that depend on it (directly or transitively).

	Every update ends up here, so the behaviour is identical regardless of
	origin. The triggers themselves (/update, /changetag, the auto-update
	daemon, /updateall) go through update_container or update_containers,
	which decide how the update is reported.

	Args:
		container_id: Container ID to update.
		container_name: Container name (used in user-facing messages).
		tag: Optional new image tag (used by the /changetag flow).
		send_fn: Function used to send user-facing messages. Receives the message
			text and returns the sent telegram Message (or None to suppress).
			If None, defaults to send_message (admin chat).
		hold_events: When True, the start/stop events of this container and
			its dependents are not announced: an update batch reports the
			outcome in one summary instead.

	Returns:
		UpdateOutcome: whether it worked, what it said, and the versions it
		went from and to. Unpacks as (ok, result).
	"""
	if send_fn is None:
		send_fn = lambda msg: send_message(message=msg)

	# Capture Compose info BEFORE the update, since the container object is recreated.
	project_name = None
	updated_service_name = None
	old_parent_id = None
	container_obj = None
	# The host comes from the reference and is used for everything below: the
	# container, its update and its project's dependents all live on the same
	# machine, and resolving it once keeps them from drifting apart.
	host_id = ref_host(container_id)
	owner = manager(host_id)
	try:
		try:
			container_obj = owner.client.containers.get(ref_id(container_id))
		except docker.errors.NotFound:
			# Recreated since the reference was taken, under the same name: an
			# update batch that updates `vpn` recreates `app` behind it, and
			# `app` is next in the batch with the id it had before. The name
			# is unique on its host and survives a recreation, so it finds the
			# container the reference meant.
			container_obj = owner.client.containers.get(container_name)
			container_id = container_ref(host_id, container_obj)
			debug(f"{container_name} was recreated since it was listed; updating it by name")
		project_name = ComposeDetector.get_project_name(container_obj)
		updated_service_name = ComposeDetector.get_service_name(container_obj)
		old_parent_id = container_obj.id
	except Exception as e:
		debug(f"Could not pre-fetch Compose info for {container_name}: {e}")

	# What was running before anything is touched: the dependents restarted
	# afterwards are those, and not the ones the user had stopped. Listed
	# sparse — the state is in the listing itself, without an inspect each.
	running_before = None
	try:
		running_before = {c.id for c in owner.client.containers.list(sparse=True)
							if c.status in ("running", "restarting")}
	except Exception as e:
		debug(f"Could not list what was running before updating {container_name}: {e}")

	old_version = running_version(host_id, container_obj) if container_obj is not None else None

	if container_obj is not None and bot_shares_namespace_with(owner, container_obj):
		warning(f"Not updating {container_name}: the bot shares its namespace")
		result = get_text("error_update_bot_shares_namespace", container_name)
		send_fn(f"{host_label(host_id)}{result}")
		return UpdateOutcome(False, result)

	old_started_at = None
	if container_obj is not None:
		old_started_at = ((container_obj.attrs or {}).get("State") or {}).get("StartedAt")
	plan = _UpdatePlan(owner=owner, host_id=host_id, reference=container_id, name=container_name, tag=tag,
						project=project_name, service=updated_service_name, old_id=old_parent_id,
						running_before=running_before, old_version=old_version, old_started_at=old_started_at)
	if not hold_events:
		return _perform_container_update(plan, send_fn, False)
	# The old container is renamed before the new one exists, and a rollback
	# can start it again under that name, so both are held.
	names = [container_name, f"{container_name}_old"]
	hold_container_events(host_id, names)
	try:
		return _perform_container_update(plan, send_fn, True)
	finally:
		release_container_events(host_id, names)


@dataclass
class UpdateOutcome:
	"""
	What an update did: whether it worked, the message saying so, and the
	versions it went from and to, None when the image does not say.

	Unpacks as (ok, result), the pair perform_container_update always
	returned, so callers that want only that keep reading it that way. A
	batch summary wants the versions too, and reads them off here.
	"""
	ok: bool
	result: str
	old_version: Optional[str] = None
	new_version: Optional[str] = None
	# The container it left, which is not the one it was asked for.
	ref: Optional[str] = None

	def __iter__(self):
		return iter((self.ok, self.result))


@dataclass
class _UpdatePlan:
	"""
	What is known about a container before its update touches it: where it
	lives, its Compose project and service, its id — the update replaces
	it —, what was running on its host, and the version it runs.
	"""
	owner: Any
	host_id: str
	reference: str
	name: str
	tag: Optional[str]
	project: Optional[str]
	service: Optional[str]
	old_id: Optional[str]
	running_before: Optional[set]
	old_version: Optional[str]
	# When the container last started, to tell afterwards whether the update
	# ever stopped it.
	old_started_at: Optional[str] = None


def _perform_container_update(plan, send_fn, hold_events):
	"""The body of perform_container_update, once the plan is drawn up."""
	owner, host_id, container_name = plan.owner, plan.host_id, plan.name
	# Send the initial "updating" progress message
	# Both the progress line and the result say which machine, the same as the
	# start/stop notifications do. Without it an update report on a multi-host
	# setup does not say where it happened.
	label = host_label(host_id)
	with sounding(False):
		x = send_fn(f'{label}{get_text("updating", container_name)}')

	# Perform the actual update
	result = owner.update(container_id=ref_id(plan.reference), container_name=container_name, message=x, bot=bot, tag=plan.tag)

	# Un resultado que se lee como una frase lleva el host al final; uno que
	# acaba en otra frase ("consulta los logs...") lo lleva delante, porque
	# una cláusula pegada después de eso queda mal. La comparación es contra
	# el mismo get_text que produce el éxito, así que no se desincroniza.
	ok = result == get_text("updated_container", container_name)

	# Resolve the freshly recreated container by name (Docker enforces unique
	# container names, and perform_update keeps the original name): it says
	# which version the update landed on, and dependents can wait on its
	# healthcheck when their compose `depends_on` declared `service_healthy`.
	new_parent_container = None
	try:
		new_parent_container = owner.client.containers.get(container_name)
	except Exception as e:
		debug(f"Could not fetch new container after update for {container_name}: {e}")

	outcome = UpdateOutcome(ok, result)
	if ok:
		outcome.old_version = plan.old_version
		if new_parent_container is not None:
			outcome.new_version = running_version(host_id, new_parent_container)
			outcome.ref = container_ref(host_id, new_parent_container)
		# In place of the progress message, in whichever chat it went to:
		# send_fn may target the notification channel (auto-update).
		sent = replace_message(x, update_result_text(host_id, container_name, outcome.old_version, outcome.new_version, ref=outcome.ref), send=send_fn, anew=True)
		_remember_named(sent, [(outcome.ref, container_name)])
		if new_parent_container is not None:
			tell_unraid_updated(owner, new_parent_container)
	else:
		# An update of the bot itself lands here too, saying it has begun.
		replace_message(x, f"{label}{result}", send=send_fn, failed=result != get_text("self_update_message"))

	# Restart dependents if applicable: only when the update got as far as
	# stopping the container they hang on. A refused one —the same container
	# already being updated, a double tap— or one whose pull failed left it
	# running as it was, and restarting them anyway recreated them against
	# the old container in the middle of another update.
	if plan.project and plan.service and (ok or not _parent_untouched(plan, new_parent_container)):
		restart_dependents_after_update(
			plan.project,
			plan.service,
			new_parent_container=new_parent_container,
			old_parent_id=plan.old_id,
			send_fn=send_fn,
			host_id=host_id,
			hold_events=hold_events,
			running_before=plan.running_before,
		)
	if ok:
		_recreate_namespace_sharers(owner, plan.old_id, new_parent_container, send_fn, hold_events, plan.running_before)
	return outcome


def tell_unraid_updated(owner, container):
	"""
	Tells Unraid, when the host is one, that `container` was just updated:
	its Docker page went on marking it "update ready" otherwise. See
	unraid.py. In the background, so that nothing waits on it, and silent
	whatever happens.
	"""
	threading.Thread(target=unraid.sync_after_update, args=(owner.client, owner.host_id, container, debug),
					 name=f"unraid-{container.name}", daemon=True).start()


def _parent_untouched(plan, new_parent_container):
	"""Whether a failed update left the container exactly as it was: never stopped."""
	if new_parent_container is None or new_parent_container.id != plan.old_id or not plan.old_started_at:
		return False
	state = (new_parent_container.attrs or {}).get("State") or {}
	return state.get("StartedAt") == plan.old_started_at and state.get("Running", True)


@_counted_as_dependents_work
def _recreate_namespace_sharers(owner, old_parent_id, new_parent_container, send_fn, hold_events, running_before=None):
	"""
	Recreates whatever still shares a namespace with the container just replaced.

	`--network container:vpn`, outside any Compose project — gluetun and the
	apps routed through it, as often as not. Only Compose dependents used to be
	looked after, so these kept running inside the network namespace of a
	container that no longer existed: alive, and cut off from the new one. And
	on their next restart they failed, pointing at an id that was gone.

	Runs after the Compose dependents, which by then point at the new id, so
	what is left matching the old one is exactly what nobody has handled.
	"""
	if not old_parent_id or new_parent_container is None or new_parent_container.id == old_parent_id:
		return
	old_refs = {f"container:{old_parent_id}", f"container:{old_parent_id[:12]}"}
	try:
		containers = owner.client.containers.list(all=True)
	except Exception as e:
		debug(f"Could not list containers to find namespace sharers: {e}")
		return
	sharers = [c for c in containers
				if any(((c.attrs.get('HostConfig') or {}).get(field) or '') in old_refs
						for field, _ in _NAMESPACE_HOSTCONFIG_FIELDS)]
	if not sharers:
		return
	names = [c.name for c in sharers] + [f"{c.name}_old" for c in sharers]
	if hold_events:
		hold_container_events(owner.host_id, names)
	try:
		for container in sharers:
			overrides = _compute_namespace_overrides(
				container, old_parent_id, new_parent_container.id,
				start=running_before is None or container.id in running_before)
			if not overrides:
				continue
			debug(f"Recreating {container.name} to follow {new_parent_container.name} into its new namespace")
			if store.get("bot.extended_messages"):
				send_fn(get_text("recreating_namespace_dependent", container.name))
			result = owner.recreate_with_overrides(container.id, container.name, overrides)
			if result != get_text("updated_container", container.name):
				send_failure(failure_text("error_recreating_namespace_dependent", container.name), send_fn)
	finally:
		if hold_events:
			release_container_events(owner.host_id, names)


# Where an update's own warnings go —the old container left behind, a
# namespace sharer that could not follow— when whoever runs the update says.
# They are sent from deep inside it, to the chat of a progress message that a
# summarised batch never has, so they went to the chat even from an automatic
# update and even while muted. A batch with somewhere of its own to report sets
# this for the length of each update; the update runs in that same thread.
_update_notify = contextvars.ContextVar("update_notify", default=None)


def update_notify(host_id, chat_id):
	"""What an update calls to warn about something on its own, on `host_id`."""
	route = _update_notify.get()
	if route is not None:
		return lambda text: route(f'{host_label(host_id)}{text}')

	def warn(text):
		with sounding(True):
			return send_message(chat_id=chat_id, message=f'{host_label(host_id)}{text}')
	return warn


def _with_update_notify(send, update):
	"""Runs `update()` with its own warnings going to `send`, when there is one."""
	if send is None:
		return update()
	token = _update_notify.set(send)
	try:
		return update()
	finally:
		_update_notify.reset(token)


def auto_update_send(message):
	"""
	Where the automatic updates report: the notification channel, or nowhere
	while muted.

	Asked on every message rather than once per batch: a batch takes minutes,
	and a mute can start or end halfway through it.
	"""
	if is_muted():
		debug(f"Message [{message}] omitted because muted")
		return None
	return send_message_to_notification_channel(message=message)


def update_container(ref, name, tag=None, send=None):
	"""
	Updates one container, reporting it the way a batch does.

	One update without extended messages used to leave four messages behind:
	the result, and the "stopped", "created" and "started" the event monitor
	adds of its own. A batch already said all of that in one progress message
	and one summary, so a single update is now a batch of one.

	The bot's own container keeps its own messages, as it does in a batch: its
	update recreates the bot, and a summary would never arrive. So do extended
	messages, which are asked for precisely to see every step.

	`send` takes the text and returns the sent message, or None to stay
	quiet. By default, the chat being answered.
	"""
	# Offered only to someone who updated it by hand, here, and not to a
	# tag change: that one picks a version rather than following the tag.
	offer = send is None and tag is None
	if send is None:
		send = lambda msg: send_message(message=msg)
	# A new tag is a different image: what the old one runs says nothing.
	if tag is None and runs_latest_image(ref, name):
		_remember_named(send(update_result_text(ref_host(ref), name, up_to_date=True, ref=ref)), [(ref, name)])
		return
	if store.get("bot.extended_messages") or is_own_container(ref_host(ref), ref_id(ref), name):
		perform_container_update(ref, name, tag=tag, send_fn=send)
		return
	_update_containers_quietly([(ref, name)], tag=tag, send=send, offer_auto_update=offer)


def update_containers(targets, up_to_date=(), missing=(), send=None, report_up_to_date=True):
	"""
	Updates several containers, as (reference, name) pairs, in the order given.

	`up_to_date`, as (reference, name) pairs, and `missing`, as (host_id, name),
	are what was ticked but had nothing left to update, or could no longer be found. They are not
	updated, only reported with the rest, so the result accounts for every
	container that was asked for. A target already running its newest image
	joins `up_to_date` here, whichever way it got into the batch.

	With extended messages every step is reported as it happens, the same as
	updating one by one. Without them — the default — a batch across several
	hosts used to bury the chat: each update announces its progress and result,
	and the event monitor adds a "stopped", "created" and "started" of its own.
	So the batch keeps one progress message, holds those events back, and ends
	in a single summary naming what failed.

	The bot's own container always goes last, and on its own with its usual
	messages: updating it recreates the bot, which would cut the batch short
	and leave the summary unsent.

	`send` is where it all goes, as in update_container; None is the chat
	being answered. The automatic updates pass the notification channel, and
	no `report_up_to_date`: what turns out to be current already is left out
	of their summary rather than reported to someone who asked for nothing.

	Each update on its own guard, the way the summarised form has always had
	them: one host that stops answering halfway through a long batch must not
	take the updates after it, the bot's own included, down with it.
	"""
	reply = send or (lambda msg: send_message(message=msg))
	current = [t for t in targets if runs_latest_image(*t)]
	if report_up_to_date:
		up_to_date = list(up_to_date) + current
	targets = [t for t in targets if t not in current]
	own = [t for t in targets if is_own_container(ref_host(t[0]), ref_id(t[0]), t[1])]
	others = [t for t in targets if t not in own]

	def guarded(ref, name):
		try:
			_with_update_notify(send, lambda: perform_container_update(ref, name, send_fn=send))
		except Exception as e:
			error(f"Could not update container {name}. Error: [{e}]")
			with sounding(True):
				_remember_named(reply(update_result_text(ref_host(ref), name, ok=False, ref=ref)), [(ref, name)])

	# The old images are deleted once all of them are updated, and before the
	# bot's own update, which recreates the bot.
	with old_images_deleted_afterwards():
		if store.get("bot.extended_messages"):
			for ref, name in others:
				guarded(ref, name)
			for ref, name in up_to_date:
				_remember_named(reply(update_result_text(ref_host(ref), name, up_to_date=True, ref=ref)), [(ref, name)])
			for host_id, name in missing:
				reply(update_result_text(host_id, name, ok=False))
		elif others or up_to_date or missing:
			_update_containers_quietly(others, up_to_date=up_to_date, missing=missing, send=send,
									   offer_auto_update=send is None)

	for ref, name in own:
		guarded(ref, name)


# How many containers of a long batch its progress shows: a few of the ones
# done, and what comes next.
PROGRESS_DONE_SHOWN = 5
PROGRESS_SHOWN = 20

def _batch_progress_text(targets, outcomes):
	"""
	The progress message of an update batch: every container, and how far it
	has got. `outcomes` is whether each of the first ones worked; the one after
	them is the one being updated.
	"""
	index, total = len(outcomes), len(targets)
	if total == 1:
		# Nothing to count: "(1/1)" only reads as noise.
		host_id, name = ref_host(targets[0][0]), targets[0][1]
		return f"{host_label(host_id)}{get_text('updating', html.escape(str(name)))}"
	first = max(0, min(index - PROGRESS_DONE_SHOWN, total - PROGRESS_SHOWN))
	hosts = {}
	for place, (ref, name) in list(enumerate(targets))[first:first + PROGRESS_SHOWN]:
		icon = "▫️" if place > index else "⏳" if place == index else "✅" if outcomes[place] else "❌"
		shown = html.escape(str(name))
		hosts.setdefault(ref_host(ref), []).append(f"{icon} {f'<b>{shown}</b>' if place == index else shown}")
	parts = [get_text("updating_batch", index + 1, total)]
	for host_id, lines in hosts.items():
		parts += filter(None, (host_line(host_id), bullets(lines)))
	left = total - first - PROGRESS_SHOWN
	if left > 0:
		parts.append(get_text("info_more", left))
	return "\n".join(parts)


def _opens_info(ref):
	"""
	What tapping a container's name sends in what is said of its update,
	asked for or automatic: its /info, to see how it was left. In a channel,
	where no button works, send_message_to_notification_channel leaves the name.
	"""
	return f"open|{ref}" if ref else None

def _remember_named(sent, named):
	"""The names behind those of a message, for when one is tapped after its container was recreated again."""
	known = [(ref, name) for ref, name in named if ref]
	if sent and known and str(sent.chat.id) != notification_channel():
		save_container_refs(sent.chat.id, sent.message_id, known)


def update_result_text(host_id, name, old=None, new=None, ok=True, up_to_date=False, ref=None):
	"""
	How the update of one container is reported, wherever it is reported
	from: the summary of an update, its result with extended messages on,
	and the bot announcing itself back from updating. Each had a text of its
	own, and changing how one looked left the others as they were.

	No counts — it worked or it did not —, laid out like every other list of
	updates: under its host, with its versions below. `ref` is the container it
	is about, for its name to open it.
	"""
	if up_to_date:
		head = get_text("updated_one_up_to_date")
	else:
		head = get_text("updated_one") if ok else get_text("updated_one_failed")
	return f"{head}\n{by_host([(host_id, container_line(name, old, new, opens=_opens_info(ref)))])}"


# How many of the containers a batch could not update get their reason shown.
FAILURES_EXPLAINED = 5

def _why_it_failed(name, result):
	"""
	What unfolds under a summary for a container it could not update: what the
	update answered when it refused, and what the log says otherwise.
	"""
	said = re.sub(r"<h3>.*?</h3>\n?", "", result or "").strip() or with_log("").strip()
	log = re.search(r"<pre>.*</pre>", said, re.DOTALL)
	said = log.group(0) if log else said
	return folded(f"📄 {html.escape(str(name))}", said) if said else ""

def _update_containers_quietly(targets, tag=None, send=None, up_to_date=(), missing=(), offer_auto_update=False):
	"""
	The summarised form of update_containers, and of update_container.

	`tag` only makes sense with one target: it is the /changetag flow's.
	`offer_auto_update` puts the button that makes it update on its own under
	the result of a single update that worked; see auto_update_offer.
	"""
	if send is None:
		send = lambda msg: send_message(message=msg)
	# Each as (host, reference, name, versions). One missing has no container.
	updated, failed, why = [], [(host_id, None, name, (None, None)) for host_id, name in missing], []
	current = [(ref_host(ref), ref, name, (None, None)) for ref, name in up_to_date]
	# The count is of what was asked for: something already up to date is
	# not an update made, and leaving it out of the total hid it.
	total = len(targets) + len(failed) + len(current)
	progress = None
	outcomes = []
	for ref, name in targets:
		host_id = ref_host(ref)
		text = _batch_progress_text(targets, outcomes)
		if progress:
			edit_message_text(text, progress.chat.id, progress.message_id)
		else:
			# What makes a sound, if anything does, is the result.
			with sounding(False):
				progress = send(text)
		forget_failures()
		try:
			outcome = _with_update_notify(send, lambda: perform_container_update(
				ref, name, tag=tag, send_fn=lambda msg: None, hold_events=True))
		except Exception as e:
			error(f"Could not update container {name}. Error: [{e}]")
			outcome = UpdateOutcome(False, "")
		outcomes.append(outcome.ok)
		if outcome.ok:
			updated.append((host_id, outcome.ref or ref, name, (outcome.old_version, outcome.new_version)))
		else:
			failed.append((host_id, ref, name, (None, None)))
			why.append(_why_it_failed(name, outcome.result))

	# The count alone left the chat asking which ones, so they are listed too.
	lines = lambda entries: by_host([(h, container_line(n, *v, opens=_opens_info(r))) for h, r, n, v in entries])
	named = [(r, n) for _h, r, n, _v in updated + failed + current]
	if total == 1:
		host_id, ref, name, versions = (updated + failed + current)[0]
		summary = update_result_text(host_id, name, *versions, ok=bool(updated), up_to_date=bool(current), ref=ref)
	else:
		summary = get_text("updated_batch", len(updated), total)
		if failed:
			summary = with_failures(summary)
		if updated:
			summary += "\n" + lines(updated)
		if failed:
			summary += get_text("updated_batch_failed") + "\n" + lines(failed)
		if current:
			summary += get_text("updated_batch_up_to_date") + "\n" + lines(current)
	offer = auto_update_offer(*targets[0]) if offer_auto_update and total == 1 and updated else None
	# A message of its own, with the time it ended at.
	if offer is not None:
		_remember_named(replace_message(progress, summary, reply_markup=offer, anew=True), named)
		return
	# In pieces when long: a big fleet's batch, a line per container and its
	# versions, went past 4096 characters and the whole summary was lost.
	first, *rest = split_for_telegram(summary)
	# Whole, and so out of the split. The last ones when there are too many.
	reasons = "".join(f"\n{reason}" for reason in list(filter(None, why))[-FAILURES_EXPLAINED:])
	if rest:
		rest[-1] += reasons
	else:
		first += reasons
	_remember_named(replace_message(progress, first, send=send, failed=bool(failed), anew=True), named)
	for piece in rest:
		_remember_named(send(piece), named)


def auto_update_offer(ref, name):
	"""
	The button under a container's "updated" that makes it update on its own
	from then on, or None when it would have nothing to do.

	Most installations update the same containers by hand time after time and
	very few have ever set one to update on its own, which suggests they do not
	know it can. Right after updating one is when it is worth saying.

	Not when it is already decided —set from the bot or by a DCB-* label, which
	the bot cannot change—, when the update check is off and nothing would run
	it, or when it might be the bot. Only for one container: for several, the
	list in /settings, where each tap is saved, already does it.
	"""
	if not store.get("bot.check_updates"):
		return None
	try:
		owner, container = find_live_container(ref, name)
	except Exception as e:
		debug(f"Could not look {name} up to offer updating it on its own: {e}")
		return None
	if container is None:
		return None
	host_id = owner.host_id
	if update_mode(host_id, container.name, container.labels) != (None, None):
		return None
	if might_be_the_bot(host_id, container_image(container)):
		return None
	markup = InlineKeyboardMarkup(row_width=1)
	markup.add(InlineKeyboardButton(get_text("button_auto_update_offer"),
									callback_data=f"autoUpdateOffer|{container_ref(host_id, container)}", style=buttons.BLUE))
	return markup

def run_compose_project(project_name, host_id=None):
	"""Starts a complete Docker Compose project respecting dependency order."""
	return _execute_compose_project_action('run', project_name, host_id=host_id)

def stop_compose_project(project_name, host_id=None):
	"""Stops a complete Docker Compose project respecting dependency order."""
	return _execute_compose_project_action('stop', project_name, host_id=host_id)

def delete_compose_project(project_name, host_id=None):
	"""
	Deletes a complete Docker Compose project.

	Args:
		project_name: Compose project name to delete
	"""
	debug(f"Running command: delete_compose_project for project {project_name}")

	host_id = host_id or host_registry.local_host_id()
	# This deletes containers and there is no undo, so every message says which
	# machine it is deleting them from.
	label = host_label(host_id)

	# Get project information, on the host the project lives on
	project_info = project_on(host_id, project_name)
	if not project_info:
		dead_end(f'{label}{get_text("error_project_not_found", html.escape(str(project_name)))}')
		return

	# The project's containers, never the bot's own, and first the ones that
	# need the others.
	containers, own = without_the_bot(host_id, project_info.containers)
	containers = manager(host_id).compose_manager.sort_containers_by_dependencies(containers)[::-1]
	shown = {container.id: name for name, container in project_containers_in_order(project_info)}
	container_count = len(containers)

	# The progress line, gone when the work is done, as for the other project actions
	progress = _start_progress(f'{label}{get_text("deleting_project", html.escape(str(project_name)), container_count)}')

	# Delete each container
	failed = []
	for container in containers:
		service_name = shown[container.id]
		if store.get("bot.extended_messages"):
			send_message(message=f'{label}{get_text("deleting_service", html.escape(str(service_name)))}')
		try:
			remove_container(container)
			forget_container(host_id, container.name)
		except Exception as e:
			error(f"Error deleting {service_name}: {e}")
			failed.append(service_name)
			send_failure(f'{label}{failure_text("error_deleting_service", html.escape(str(service_name)))}')

	_finish_progress(progress, f'{host_label(host_id)}{project_result("project_deleted_success", project_name, failed, container_count, container_count - len(failed))}')
	_tell_bot_skipped(host_id, own)

def _logs_back_key(chat_id, message_id):
	return f"logs_back_{chat_id}_{message_id}"

def _logs_markup_of(chat_id, message_id, containerId, following):
	"""The buttons of a /logs already in the chat, with the way back it was opened with."""
	return logs_markup(containerId, following, read_cache_item(_logs_back_key(chat_id, message_id)))

def logs(containerId, containerName, back=None):
	"""
	Sends the end of a container's log, and follows it for a while, as
	`tail -f` does. `back` is where its Back goes, when it was not picked from
	the list of containers: "" for nowhere, as from a notice, which is above.
	"""
	debug(f"Running command: logs for container {containerName}")
	body = read_logs(containerId, containerName)
	if body is None:
		dead_end(failure_text("error_showing_logs_container", containerName))
		return
	following, read_at = LOGS_FOLLOW_FOR > 0, datetime.now()
	sent = send_message(message=logs_message(body, following, read_at), reply_markup=logs_markup(containerId, following, back))
	if sent:
		if back is not None:
			write_cache_item(_logs_back_key(sent.chat.id, sent.message_id), back)
		else:
			delete_cache_item(_logs_back_key(sent.chat.id, sent.message_id))
		# Its buttons name the container by reference: this is where its name
		# is found again when they are pressed.
		save_container_refs(sent.chat.id, sent.message_id, [(containerId, containerName)])
		if following:
			log_followers.follow(containerId, containerName, sent.chat.id, sent.message_id, shown=(body, read_at))


def read_logs(containerId, containerName):
	"""The /logs body for a container, or None when its log cannot be read."""
	try:
		return manager_for(containerId).show_logs(container_id=ref_id(containerId), container_name=containerName)
	except host_registry.HostUnavailable as e:
		debug(f"Cannot read the logs of {containerName}: {e}")
		return None


def logs_message(body, following, read_at):
	"""A /logs message: the log, and under it whether it is being followed or when it was read."""
	if following:
		state = get_text("logs_following", LOGS_FOLLOW_EVERY)
	else:
		state = get_text("logs_paused", time_ago(read_at.timestamp(), read_at.strftime("%H:%M")))
	return f"{body}\n{footer(state)}"


def logs_markup(containerId, following, back=None):
	"""Pause or Resume, and under it the way back —to the list it was picked from, unless told— and out."""
	if following:
		toggle = InlineKeyboardButton(get_text("button_logs_pause"), callback_data=f"logsPause|{containerId}")
	else:
		toggle = InlineKeyboardButton(get_text("button_logs_resume"), callback_data=f"logsFollow|{containerId}")
	markup = InlineKeyboardMarkup(row_width=1)
	markup.add(toggle)
	if back == "":
		markup.add(InlineKeyboardButton(get_text("button_close"), callback_data="cerrar"))
		return markup
	return _add_navigation(markup, back if isinstance(back, str) else picker_again("Logs", containerId))


class LogFollowers:
	"""
	The /logs being followed: at most one per chat.

	Each is repainted by a thread of its own, every LOGS_FOLLOW_EVERY seconds
	and only when the log has changed, until LOGS_FOLLOW_FOR has gone by or
	it is paused; then it is left at rest, saying when it was read. A second
	/logs in the same chat rests the first: two followed at once would be
	twenty-four edits a minute, past the twenty a group takes.
	"""

	def __init__(self):
		self._lock = threading.Lock()
		# {chat_id: the one followed there, as {"message", "stop", "quiet"}}.
		self._following = {}

	def follow(self, containerId, containerName, chat_id, message_id, shown=None):
		"""
		Follows the log in a message, from now. `shown` is the log it already
		shows and when it was read, so the first read changes nothing when the
		log has not moved; without it the message is repainted at once.
		"""
		if LOGS_FOLLOW_FOR <= 0:
			self.rest(containerId, containerName, chat_id, message_id)
			return
		current = {"message": message_id, "stop": threading.Event(), "quiet": False}
		with self._lock:
			previous = self._following.get(chat_id)
			self._following[chat_id] = current
		if previous:
			# The same message pressed twice is followed by the newest thread
			# alone; the older one goes without painting it at rest.
			previous["quiet"] = previous["message"] == message_id
			previous["stop"].set()
		threading.Thread(target=self._run, name=f"logs-{containerName}", daemon=True,
						args=(containerId, containerName, chat_id, current, shown)).start()

	def pause(self, containerId, containerName, chat_id, message_id):
		"""Leaves a message at rest. Its thread does it; without one —the bot restarted since— it is done here."""
		with self._lock:
			current = self._following.get(chat_id)
		if current and current["message"] == message_id:
			current["stop"].set()
		else:
			self.rest(containerId, containerName, chat_id, message_id)

	def rest(self, containerId, containerName, chat_id, message_id, body=None, read_at=None, current=None):
		"""
		Paints a message at rest: the log as last read, when, and Resume. Not
		when it shows something else by the time the log has been read:
		`current` is what follow keeps of it.
		"""
		if body is None:
			body, read_at = read_logs(containerId, containerName), datetime.now()
		gone = (lambda: current["quiet"]) if current else None
		if moved_on(chat_id, message_id) or gone and gone():
			return
		if body is None:
			# With its buttons, to try again or go back to the list.
			edit_message_text_sync(failure_text("error_showing_logs_container", containerName), chat_id, message_id,
									reply_markup=_logs_markup_of(chat_id, message_id, containerId, following=False), gone=gone)
			return
		edit_message_text_sync(logs_message(body, False, read_at), chat_id, message_id,
								reply_markup=_logs_markup_of(chat_id, message_id, containerId, following=False), gone=gone)

	def drop(self, chat_id, message_id):
		"""Stops following a message that now shows something else, leaving it as it is."""
		with self._lock:
			current = self._following.get(chat_id)
		if current and current["message"] == message_id:
			current["quiet"] = True
			current["stop"].set()

	def _forget(self, chat_id, current):
		with self._lock:
			if self._following.get(chat_id) is current:
				del self._following[chat_id]

	def _run(self, containerId, containerName, chat_id, current, shown):
		message_id = current["message"]
		deadline = time.monotonic() + LOGS_FOLLOW_FOR
		try:
			if shown:
				body, read_at = shown
				painted = logs_message(body, True, read_at)
			else:
				# Resumed: the footer and the button change at once.
				body, read_at = read_logs(containerId, containerName), datetime.now()
				if body is None:
					self.rest(containerId, containerName, chat_id, message_id, current=current)
					return
				if current["quiet"]:
					return
				painted = logs_message(body, True, read_at)
				if not edit_message_text_sync(painted, chat_id, message_id,
												reply_markup=_logs_markup_of(chat_id, message_id, containerId, following=True),
												gone=lambda: current["quiet"]):
					return
			unreadable = False
			while not current["stop"].wait(LOGS_FOLLOW_EVERY) and time.monotonic() < deadline:
				fresh = read_logs(containerId, containerName)
				if fresh is None:
					# Gone, or its host stopped answering: left at rest as last read.
					unreadable = True
					break
				body, read_at = fresh, datetime.now()
				text = logs_message(body, True, read_at)
				if text == painted:
					continue
				if current["stop"].is_set():
					break
				if not edit_message_text_sync(text, chat_id, message_id,
												reply_markup=_logs_markup_of(chat_id, message_id, containerId, following=True),
												gone=lambda: current["quiet"]):
					# Closed, or no longer editable: nothing left to follow.
					return
				painted = text
			if current["quiet"]:
				return
			if unreadable:
				self.rest(containerId, containerName, chat_id, message_id, body, read_at, current)
			else:
				# Read once more: at rest it says when, and that should be now.
				self.rest(containerId, containerName, chat_id, message_id, current=current)
		except Exception as e:
			error(f"Error following the logs of {containerName}: [{e}]")
		finally:
			self._forget(chat_id, current)


log_followers = LogFollowers()


def log_file(containerId, containerName):
	debug(f"Running command: log_file for container {containerName}")
	result = manager_for(containerId).show_logs_raw(container_id=ref_id(containerId), container_name=containerName)
	if result is None:
		dead_end(failure_text("error_showing_logs_container", containerName))
		return
	text, cut = result
	if not text.strip():
		# An empty file is one Telegram refuses, and it read as a failure.
		send_message(message=f'{host_label(ref_host(containerId))}{title(get_text("logs", containerName))}\n{get_text("logs_empty")}',
					reply_markup=_add_navigation(InlineKeyboardMarkup(), picker_again("Logfile", containerId)))
		return
	fichero_temporal = get_temporal_file(text, f'logs_{containerName}')
	x = send_message(message=get_text("loading_file"))
	# The file stays in the chat long after the menu that asked for it, so
	# this is the only thing left saying which machine it came from.
	about = f'{host_label(ref_host(containerId))}{title(get_text("logs", containerName))}'
	if cut:
		about += f'\n{get_text("logs_truncated", LOGFILE_MAX_BYTES // (1024 * 1024))}'
	if not _send_file_screen("Logfile", containerId, f"{about}\n{buttons.FILE}", fichero_temporal, about, x):
		# Said, rather than the loading message just going away.
		send_message(message=failure_text("error_showing_logs_container", containerName),
					reply_markup=_add_navigation(InlineKeyboardMarkup(), picker_again("Logfile", containerId)))

def picker_again(action_type, ref):
	"""What a container's screen sends to go back to the list it was picked from."""
	return f"pickFrom|{action_type}|{ref}"

def _send_file_screen(action_type, ref, text, document, caption, over):
	"""
	send_with_file for what was picked from the list of `action_type`, `ref`,
	with the way back to it. Opened from /start, that list goes back there.
	"""
	origin = pending_start_origin()
	sent = send_with_file(text, document, caption, _add_navigation(InlineKeyboardMarkup(), picker_again(action_type, ref)), over=over)
	if sent and origin:
		withdraw_start_menu()
		set_start_origin(sent.chat.id, sent.message_id, origin)
	return sent

def get_temporal_file(data, fileName):
	fichero_temporal = io.BytesIO(data.encode('utf-8'))
	fecha_hora_actual = datetime.now()
	formato = "%Y.%m.%d_%H.%M.%S"
	fecha_hora_formateada = fecha_hora_actual.strftime(formato)
	fichero_temporal.name = f"{fileName}_{fecha_hora_formateada}.txt"
	return fichero_temporal

def mute(minutes, asked=False, extend_only=False):
	"""
	Mute the bot with thread-safe lock to prevent race conditions.

	`asked` is for a /mute someone typed or pressed: that one is always
	confirmed. Without extended messages it used to answer nothing at all,
	which reads as the command not having worked. A scheduled mute stays
	quiet unless extended messages are on, as it always has.

	`extend_only` is for a scheduled one, which only ever lengthens a
	silence: a half-hour task at 23:00 cut a /mute until 06:00 short at
	23:30.
	"""
	global _unmute_timer

	if minutes == 0:
		unmute(asked=asked)
		return

	# Use lock to prevent race conditions with unmute timer
	# Acotado aquí, que es por donde pasan tanto /mute como una programación
	# de mute: los minutos de una tarea guardada pueden ser cualquier cosa, y
	# un número absurdo mata el temporizador y deja al bot mudo sin retorno.
	try:
		minutes = max(0, min(int(minutes), MUTE_MAX_MINUTES))
	except (TypeError, ValueError):
		warning(f"Ignoring a mute of {minutes!r}: not a number of minutes")
		return

	with _mute_lock:
		if extend_only and _mute_until() >= time.time() + minutes * 60:
			debug(f"Mute of {minutes} minutes not applied: a longer one is running")
			return
		# Cancel any existing unmute timer
		if _unmute_timer is not None:
			_unmute_timer.cancel()
			_unmute_timer = None

		store.state_set("mute_until", time.time() + minutes * 60)
		debug(f"Bot muted for {minutes} minutes")
		if asked or store.get("bot.extended_messages"):
			send_message(message=get_text("muted", day_and_time(datetime.fromtimestamp(time.time() + minutes * 60))))
		# Daemon como todo lo demás que el bot arranca: sin eso el intérprete
		# espera a unirlo al salir, así que un /mute de una hora dejaba al
		# contenedor sin apagarse hasta que Docker lo mataba a SIGKILL.
		_unmute_timer = threading.Timer(minutes * 60, unmute)
		_unmute_timer.daemon = True
		_unmute_timer.start()

def unmute(asked=False):
	"""
	Unmute the bot with thread-safe lock to prevent race conditions.

	`asked` as in mute(): a /mute 0 is confirmed; the timer running out is
	only said with extended messages on.
	"""
	global _unmute_timer

	# Use lock to prevent race conditions with mute timer
	with _mute_lock:
		# Cancel any existing unmute timer
		if _unmute_timer is not None:
			_unmute_timer.cancel()
			_unmute_timer = None

		store.state_set("mute_until", 0)
		debug("Bot unmuted")
		if asked or store.get("bot.extended_messages"):
			send_message(message=get_text("unmuted"))
	# On a thread of its own: it asks the hosts, and goes where the notices go
	# rather than where the mute was ended from.
	threading.Thread(target=say_what_was_kept, name="after-mute", daemon=True).start()

# The bot's own notices that are said once and came while muted, by what they
# are about. Dropped, nothing would ever say them again.
_unsaid = {}
_unsaid_lock = threading.Lock()

def keep_or_cancel(about, say):
	"""
	Keeps `say`, which says something, for when the mute ends.

	Another one about the same thing while the first waits is that it is over
	—a container that was missing and is back—: neither is news then.
	"""
	with _unsaid_lock:
		if _unsaid.pop(about, None) is None:
			_unsaid[about] = say

def forget_kept(about):
	"""What it was about is gone: nothing is to be said of it any more."""
	with _unsaid_lock:
		_unsaid.pop(about, None)

def notify_or_keep(about, message):
	"""Sends one of the bot's own notices, or keeps it for when the mute ends: see keep_or_cancel."""
	if is_muted():
		debug(f"Message [{message}] kept until the mute ends")
		keep_or_cancel(about, lambda: send_message_to_notification_channel(message=message))
		return
	send_message_to_notification_channel(message=message)

def say_what_was_kept():
	"""Says, once the mute has ended, what came during it and nothing would say again."""
	with _unsaid_lock:
		kept = list(_unsaid.values())
		_unsaid.clear()
	for say in kept:
		try:
			say()
		except Exception as e:
			error(f"Could not say something kept while muted. Error: [{e}]")
	# On disk, as the updates themselves are: a check that finds one takes it
	# for announced, also after a restart.
	if store.state_get("updates_unannounced"):
		store.state_set("updates_unannounced", False)
		own, others = [], []
		for ref, name in pending_updates():
			(own if is_own_container(ref_host(ref), ref_id(ref), name) else others).append([ref, name])
		if others:
			send_update_list(others)
		for ref, name in own:
			announce_own_update(ref, name)

def _mute_until():
	"""Epoch second the mute expires at, or 0 when not muted."""
	try:
		return float(store.state_get("mute_until") or 0)
	except (TypeError, ValueError):
		return 0

def is_muted():
	return time.time() < _mute_until()

def check_mute():
	"""Restores a mute that was still running when the bot last stopped."""
	global _unmute_timer

	mute_until = _mute_until()
	if mute_until == 0:
		return

	if time.time() >= mute_until:
		# The mute expired while the bot was down.
		unmute()
	elif _unmute_timer is None:
		# Still muted: re-arm the timer for whatever is left of it.
		_unmute_timer = threading.Timer(mute_until - time.time(), unmute)
		_unmute_timer.daemon = True
		_unmute_timer.start()

# Muting from the command line, as 4.x allowed: a script writes the epoch
# second the mute ends at into EXTERNAL_MUTE_FILE, without going through
# Telegram, either with dcb-mute or by hand:
#   docker exec docker-controller-bot dcb-mute 60
#   docker exec docker-controller-bot sh -c 'echo $(( $(date +%s) + 3600 )) > /app/config/.muted_until'
# 0, or any second already past, unmutes. This applies it through mute() like
# a /mute would and deletes it, once at startup and then while the bot runs,
# so one written with the bot stopped, a 4.x one included, is no different.
# Whichever comes last, the file or a /mute, is the one in force.
# One stat() per pass, so checking often costs nothing and a mute lands fast.
EXTERNAL_MUTE_POLL_SECONDS = 2
# A file younger than this may still be half written by the shell redirection.
EXTERNAL_MUTE_SETTLE_SECONDS = 1

def check_external_mute():
	"""Applies and deletes the .muted_until a script has written. One pass."""
	path = os.path.join(store.root(), EXTERNAL_MUTE_FILE)
	try:
		if time.time() - os.path.getmtime(path) < EXTERNAL_MUTE_SETTLE_SECONDS:
			return
		with open(path, "r", encoding="utf-8") as handle:
			content = handle.readline().strip()
		os.remove(path)
	except FileNotFoundError:
		return
	except OSError as e:
		# Not applied: a file that cannot be deleted would otherwise be applied
		# again, and announced again, on every pass.
		warning(f"Could not read or delete the external mute file {path}: {e}")
		return

	try:
		until = float(content or 0)
	except ValueError:
		until = math.nan
	if not math.isfinite(until):
		warning(f"Ignoring the external mute file {path}: {content!r} is not an epoch second")
		return

	remaining = until - time.time()
	if remaining <= 0:
		if is_muted():
			unmute()
	else:
		# Rounded up to whole minutes, which is what mute() takes: the mute
		# starts at once and may end up to a minute after the second written.
		mute(int((remaining + 59) // 60))

def _external_mute_loop():
	while True:
		try:
			check_external_mute()
		except Exception as e:
			error(f"External mute watcher: {e}")
		time.sleep(EXTERNAL_MUTE_POLL_SECONDS)

# How much of a compose is shown in its message. The file has all of it.
COMPOSE_SHOWN_MAX_CHARS = 20000

def compose(containerId, containerName):
	debug(f"Running command: compose for container {containerName}")
	result = manager_for(containerId).get_docker_compose(container_id=ref_id(containerId), container_name=containerName)
	if result is None:
		dead_end(failure_text("error_showing_compose_container", containerName))
		return
	fichero_temporal = io.BytesIO(result.encode('utf-8'))
	fichero_temporal.name = "docker-compose.txt"
	x = send_message(message=get_text("loading_file"))
	shown = result if len(result) <= COMPOSE_SHOWN_MAX_CHARS else result[:COMPOSE_SHOWN_MAX_CHARS] + "\n…"
	about = f'{host_label(ref_host(containerId))}{title(f"📃 {html.escape(str(containerName))}")}\n{get_text("compose", html.escape(str(containerName)))}'
	content = f'<pre><code class="language-yaml">{html.escape(shown)}</code></pre>'
	_send_file_screen("Compose", containerId, f'{about}\n{folded("docker-compose", content)}\n{buttons.FILE}',
					fichero_temporal, about, x)

def _parse_docker_time(value):
	"""A timestamp from the Docker API as an aware datetime, or None for its zero."""
	if not value or str(value).startswith("0001-"):
		return None
	text = str(value).replace("Z", "+00:00")
	# Docker writes nanoseconds; Python reads up to microseconds.
	text = re.sub(r"(\.\d{6})\d+", r"\1", text)
	try:
		return datetime.fromisoformat(text)
	except ValueError:
		return None


def _local_time(moment):
	return moment.astimezone().strftime("%Y-%m-%d %H:%M") if moment else None


def container_stats(container):
	"""
	One reading of a running container's usage, the way `docker stats` takes
	it — memory without the page cache it could give back —, or None.
	"""
	try:
		return _read_stats(container.stats(stream=False))
	except Exception as e:
		# A missing figure, or one in a shape this does not expect, costs the
		# resources line and not the whole of /info.
		debug(f"Statistics of {container.name} not available: {e}")
		return None


def _read_stats(stats):
	"""The figures container_stats reports, out of one stats sample."""
	result = {}
	cpu, precpu = stats.get("cpu_stats") or {}, stats.get("precpu_stats") or {}
	cpu_delta = (cpu.get("cpu_usage") or {}).get("total_usage", 0) - (precpu.get("cpu_usage") or {}).get("total_usage", 0)
	system_delta = (cpu.get("system_cpu_usage") or 0) - (precpu.get("system_cpu_usage") or 0)
	cpus = cpu.get("online_cpus") or len((cpu.get("cpu_usage") or {}).get("percpu_usage") or []) or 1
	result["cpu"] = (cpu_delta / system_delta) * cpus * 100 if system_delta > 0 and cpu_delta > 0 else 0.0
	memory = stats.get("memory_stats") or {}
	if memory.get("usage") is not None:
		breakdown = memory.get("stats") or {}
		cache = breakdown.get("inactive_file", breakdown.get("total_inactive_file", 0)) or 0
		result["memory"] = max(memory["usage"] - cache, 0)
		result["memory_limit"] = memory.get("limit")
	networks = stats.get("networks")
	if isinstance(networks, dict):
		result["rx"] = sum(n.get("rx_bytes", 0) for n in networks.values())
		result["tx"] = sum(n.get("tx_bytes", 0) for n in networks.values())
	io = (stats.get("blkio_stats") or {}).get("io_service_bytes_recursive")
	if isinstance(io, list):
		result["read"] = sum(e.get("value", 0) for e in io if str(e.get("op", "")).lower() == "read")
		result["write"] = sum(e.get("value", 0) for e in io if str(e.get("op", "")).lower() == "write")
	result["pids"] = (stats.get("pids_stats") or {}).get("current")
	return result


def last_check_moment(host_id, name):
	"""When a container was last checked for an update, as an epoch second, or None."""
	try:
		return datetime.fromisoformat(store.update_checked_at(host_id, name) or "").timestamp()
	except ValueError:
		return None


def gather_container_info(owner, container):
	"""
	Everything /info shows about a container, as plain values.

	From what is already at hand: the inspect output, its image, one reading
	of its stats when it runs, the update cache, the schedules, and a sparse
	listing of the host to know who shares its network or depends on it.
	The one thing that leaves the host is checking that a release page
	exists, so the link never leads to a 404.
	"""
	host_id = owner.host_id
	attrs = container.attrs or {}
	config = attrs.get("Config") or {}
	host_config = attrs.get("HostConfig") or {}
	state = attrs.get("State") or {}
	labels = config.get("Labels") or {}
	status = container.status
	info = {
		"name": container.name,
		"host": None if host_registry.is_single_host() else host_registry.alias(host_id),
		"own": is_own_container(host_id, container.id, container.name),
		"status": status,
		# Docker keeps the last one of a container that stopped: "unhealthy",
		# for any that was stopped on purpose.
		"health": (state.get("Health") or {}).get("Status") if status in (*STATES_UP, "paused") else None,
		"restarts": attrs.get("RestartCount", 0),
		# Twelve, as `docker ps` shows them: the five the buttons carry are an
		# internal shorthand, not something to read.
		"short_id": container.id[:12],
		"created": _local_time(_parse_docker_time(attrs.get("Created"))),
		"image": config.get("Image", ""),
	}

	# Since when it is in the state it is in.
	moment = _parse_docker_time(state.get("StartedAt") if status in ("running", "paused", "restarting") else state.get("FinishedAt"))
	if moment:
		# The moment and not how long ago: it is kept, to be drawn again when a
		# button of the message is pressed, and "since" went forward with it.
		info["since_at"] = moment.timestamp()
	if status in ("exited", "dead"):
		info["oom"] = bool(state.get("OOMKilled"))
		if state.get("ExitCode") is not None:
			info["exit_code_text"] = describe_exit_code(state.get("ExitCode"))
	policy = host_config.get("RestartPolicy") or {}
	if policy.get("Name") and policy["Name"] != "no":
		info["restart_policy"] = policy["Name"] + (f":{policy['MaximumRetryCount']}" if policy.get("MaximumRetryCount") else "")

	# The image: what it is, which version, and where to read about it.
	try:
		image = container.image
		image_attrs = image.attrs or {}
		info["image_digest"] = image.id.replace("sha256:", "")[:12]
		info["image_size"] = sizeof_fmt(image_attrs.get("Size", 0)) if image_attrs.get("Size") else None
		created = _parse_docker_time(image_attrs.get("Created"))
		info["image_created"] = created.astimezone().strftime("%Y-%m-%d") if created else None
		image_labels = (image_attrs.get("Config") or {}).get("Labels") or {}
	except Exception as e:
		debug(f"Could not read the image of {container.name}: {e}")
		image_labels = {}
	info["version"] = running_version(host_id, container)
	info["release_notes_url"] = release_notes_url(image_labels.get("org.opencontainers.image.source"), info["version"])
	info["registry_url"], info["registry_name"] = build_registry_url(info["image"])
	platform = container_platform(container)
	host_architecture = get_my_architecture(host_id)
	if platform and host_architecture:
		architecture = platform.split("/", 1)[1] if "/" in platform else platform
		if docker_architectures.get(architecture.split("/")[0], architecture.split("/")[0]) != host_architecture:
			info["foreign_platform"] = architecture
			info["host_architecture"] = host_architecture

	# Updates, and how the bot treats it.
	info["update_mode"], info["update_mode_label"] = update_mode(host_id, container.name, labels)
	info["notification_level"], info["notification_label"] = notification_level(host_id, container.name, labels)
	# Ignored is never pending, here as in /updateall: see update_available.
	info["has_update"] = (False if info["update_mode"] == "ignore"
						  else read_container_update_status(info["image"], container.name, host_id))
	info["update_versions"] = store.update_versions(host_id, container.name)
	info["last_check_at"] = last_check_moment(host_id, container.name)
	info["schedules"] = [
		(task["name"], task["cron"]) for task in schedule_manager.all()
		if task["enabled"] and task["container"] == container.name and task["host"] == host_id]

	# What it uses, and what it is allowed to.
	if status == "running":
		info["stats"] = container_stats(container)
	if host_config.get("NanoCpus"):
		info["cpu_limit"] = host_config["NanoCpus"] / 1e9
	elif (host_config.get("CpuQuota") or 0) > 0:
		info["cpu_limit"] = host_config["CpuQuota"] / (host_config.get("CpuPeriod") or DEFAULT_CPU_PERIOD)
	info["memory_limit"] = host_config.get("Memory") or None
	gpus = [r for r in host_config.get("DeviceRequests") or []
			if "gpu" in [cap for group in (r.get("Capabilities") or []) for cap in group]]
	if gpus:
		request = gpus[0]
		count = get_text("info_all") if request.get("Count") == -1 else (request.get("Count") or len(request.get("DeviceIDs") or []))
		info["gpu"] = ", ".join(str(part) for part in (request.get("Driver"), count) if part)
	info["privileged"] = bool(host_config.get("Privileged"))
	info["all_capabilities"] = "ALL" in [str(c).upper() for c in host_config.get("CapAdd") or []]

	# Where it is reachable, and who it shares that with.
	try:
		neighbours = owner.client.containers.list(all=True, sparse=True)
	except Exception as e:
		debug(f"Could not list the neighbours of {container.name}: {e}")
		neighbours = []
	names = {c.id: container_listing.own_name({"Id": c.id, **c.attrs}) for c in neighbours}
	# Which container each name is, by its own and by its service's: the ones
	# the text names open theirs.
	by_name, by_service = {name: [make_ref(owner.host_id, cid), name] for cid, name in names.items()}, {}
	mode = host_config.get("NetworkMode") or ""
	if mode.startswith("container:"):
		target = mode.split(":", 1)[1]
		info["network_of"] = next((name for cid, name in names.items() if cid.startswith(target) or target.startswith(cid)), target[:12])
	elif mode in ("host", "none"):
		info["network_mode"] = mode
	else:
		info["networks"] = [(name, settings.get("IPAddress") or settings.get("GlobalIPv6Address") or "")
							for name, settings in ((attrs.get("NetworkSettings") or {}).get("Networks") or {}).items()]
	refs = {f"container:{container.id}", f"container:{container.id[:12]}"}
	info["shared_by"] = sorted(names[c.id] for c in neighbours
								if ((c.attrs.get("HostConfig") or {}).get("NetworkMode") or "") in refs)
	ports = []
	for host_ip, published, inside in published_ports(container):
		entry = f"{published} → {inside}" if host_ip in ("", "0.0.0.0", "::") else f"{host_ip}:{published} → {inside}"
		if entry not in ports:
			ports.append(entry)
	# By number, and not in the order Docker keeps them, which is any.
	info["ports"] = sorted(ports, key=lambda entry: int(re.search(r"(\d*) →", entry).group(1) or 0))

	# What it keeps.
	info["mounts"] = [(mount.get("Name") if mount.get("Type") == "volume" and mount.get("Name") and len(mount.get("Name")) != 64
						else ("tmpfs" if mount.get("Type") == "tmpfs" else mount.get("Source") or mount.get("Name") or "?"),
						mount.get("Destination", "?"), not mount.get("RW", True))
						for mount in attrs.get("Mounts") or []]
	# compose's short `tmpfs:` is not among the mounts.
	listed = {target for _, target, _ in info["mounts"]}
	info["mounts"] += [("tmpfs", target, False) for target in host_config.get("Tmpfs") or {} if target not in listed]

	# What it is part of.
	project = labels.get("com.docker.compose.project")
	if project:
		service = labels.get("com.docker.compose.service")
		info["compose_project"], info["compose_service"] = project, service
		info["depends_on"] = owner.compose_manager.get_service_dependencies(container)
		# A sparse listing has no `.labels`: they are in its raw attributes.
		def sparse_labels(c):
			return c.attrs.get("Labels") or {}
		# A service with several says nothing of which of them would be opened.
		services = {}
		for c in neighbours:
			if sparse_labels(c).get("com.docker.compose.project") == project:
				services.setdefault(sparse_labels(c).get("com.docker.compose.service") or names[c.id], []).append(by_name[names[c.id]])
		by_service = {service: refs[0] for service, refs in services.items() if len(refs) == 1}
		# Its replicas are one service.
		info["dependents"] = sorted({
			sparse_labels(c).get("com.docker.compose.service") or names.get(c.id, "")
			for c in neighbours
			if sparse_labels(c).get("com.docker.compose.project") == project and c.id != container.id
			and service in [d.split(":")[0].strip() for d in
							sparse_labels(c).get("com.docker.compose.depends_on", "").split(",") if d.strip()]})
	# Only the ones it names: a host can have hundreds, and this is kept.
	info["refs"] = {
		"containers": {name: by_name[name] for name in (info.get("network_of"), *info["shared_by"]) if name in by_name},
		"services": {name: by_service[name] for name in (*(info.get("depends_on") or ()), *(info.get("dependents") or ())) if name in by_service}}
	return info


def _info_screen(containerId, containerName):
	"""The /info of a container as it is now: its text, its buttons and what they were made of, None when it could not be read."""
	result, possible_update, can_start, gathered = manager_for(containerId).get_info(container_id=ref_id(containerId), container_name=containerName)
	updates = notifications = None
	if gathered is not None:
		mode, label = gathered["update_mode"], gathered["update_mode_label"]
		updates = (mode, label, next_update_mode(ref_host(containerId), mode, gathered.get("image") or ""))
		level, label = gathered.get("notification_level"), gathered.get("notification_label")
		notifications = (level, label, NEXT_NOTIFICATION_LEVEL[level])
	known = gathered or {}
	return result, info_markup(containerId, possible_update, can_start, updates, notifications,
								status=known.get("status"), own=bool(known.get("own"))), gathered

def info(containerId, containerName, trail=()):
	"""Sends a container's /info. `trail` are the screens it was opened through: see THE WAY BACK FROM A NAME."""
	debug(f"Running command: info for container {containerName}")
	x = send_message(message=get_text("obtaining_info", containerName))
	try:
		result, markup, gathered = _info_screen(containerId, containerName)
	finally:
		# For what comes next to be painted on it, that its host does not
		# answer too: said apart, this stayed there for good.
		if x:
			leave_message(x.message_id)
	sent = send_message(message=result, reply_markup=markup)
	if sent and gathered is not None:
		note_info(sent.chat.id, sent.message_id, containerId, containerName, gathered)
	if sent:
		note_trail(sent, [*trail, ["info", containerId, containerName]])


# --- THE WAY BACK FROM A NAME ---------------------------------------------
#
# A container named in /list, in /ports, in /schedule, in a project's
# information or in another's /info opens its own when it is tapped, over that screen, and its
# Back returns there. As one leads to another, what a message keeps is the whole
# way: the screens it went through, the one it shows last, each as [kind, what
# it takes]. Going back asks for them again instead of painting what they said:
# with a container stopped from its /info, a list kept from before had it running.

# Past this many the first ones are forgotten: two containers that name each
# other can be gone through for ever.
TRAIL_MAX = 20

def _trail_key(chat_id, message_id):
	return f"trail_{chat_id}_{message_id}"

def note_trail(sent, trail):
	set_trail(sent.chat.id, sent.message_id, trail)

def set_trail(chat_id, message_id, trail):
	write_cache_item(_trail_key(chat_id, message_id), list(trail)[-TRAIL_MAX:])

def screen_trail(chat_id, message_id):
	return read_cache_item(_trail_key(chat_id, message_id)) or []

def clear_trail(chat_id, message_id):
	delete_cache_item(_trail_key(chat_id, message_id))

def trail_below_info(chat_id, message_id, ref, name):
	"""What is under a container's /info on a message that has left it for something of its own, as its log."""
	*below, last = screen_trail(chat_id, message_id) or [[]]
	return below if last[:1] == ["info"] and last[2] == name and ref_host(last[1]) == ref_host(ref) else []

def leave_for_name(chat_id, message_id):
	"""
	Leaves a screen for something one of its names opens, and says which
	screens are then under it. One sent in several messages stays, and what it
	opens goes below: painted on a piece of it, the list was left with a hole.
	And so does what is no menu, as the result of an update: it is in the chat
	to say what was done.
	"""
	pressed = _pressed_message(chat_id, message_id)
	closes = pressed is not None and any(data == "cerrar" for row in pressed["rows"] for _text, data, *_ in row)
	if companions(chat_id, message_id) or not closes:
		return [["apart"]]
	if moved_on(chat_id, message_id):
		return [["apart"]]
	leave_screen(chat_id, message_id)
	return screen_trail(chat_id, message_id)

def go_back(chat_id, message_id):
	"""Back from what a name opened, to the screen it is on. From a container picked from the list of them, to that list."""
	*trail, left = screen_trail(chat_id, message_id) or [[]]
	if not trail:
		clear_trail(chat_id, message_id)
		# To where it was picked: its host's list, with its project unfolded.
		if left[:1] == ["info"]:
			send_picker("Info", host_id=ref_host(left[1]), acted=[left[2]])
		elif left[:1] == ["project"]:
			send_picker("Info", host_id=left[1], project=left[2])
		else:
			send_picker("Info")
		return
	# Also for the ones that only close: this is the menu that was left.
	hand_over_start_menu(chat_id, pending_start_origin(), any_keyboard=True)
	kind, *args = trail.pop()
	if kind == "apart":
		# The list it was opened from is still there, above: with this one gone
		# that is what is seen. It was left to be painted on, and nothing is.
		return
	if kind == "list":
		send_list()
	elif kind == "ports":
		show_container_ports(*args)
	elif kind == "project":
		send_project_info(*args, trail)
	elif kind == "picked":
		# From what was said of one picked from a list, to that list.
		send_picker(args[0], host_id=ref_host(args[1]), acted=[args[1]])
	elif kind in ("schedules", "schedule"):
		# Imported here and not at the top: schedules builds on this module.
		import schedules
		schedules.show_again(*args)
	else:
		ref, name = args
		current_id, silent = locate_container_on_host(ref_host(ref), name)
		if silent is not None:
			raise host_registry.HostUnavailable(ref_host(ref), silent)
		if current_id:
			info(make_ref(ref_host(ref), current_id), name, trail)
			return
		sent = dead_end(f'{host_label(ref_host(ref))}{get_text("container_does_not_exist", html.escape(name))}', back="infoBack")
		if sent:
			note_trail(sent, [*trail, ["info", ref, name]])

# What can be done with a container from a message about it: its /info, or the
# notice that something went wrong with it.
CONTAINER_ACTIONS = {"run": "start_cmd_run", "stop": "start_cmd_stop", "restart": "start_cmd_restart"}

def act_from_message(chat_id, message_id, action, containerId, containerName):
	"""
	Does one of CONTAINER_ACTIONS from a message that stays: what was done is
	told below, as always, and an /info is painted again as it is afterwards.
	"""
	if action not in CONTAINER_ACTIONS:
		warning(f"Unknown container action: {action}")
		return
	{"run": run, "stop": stop, "restart": restart}[action](containerId, containerName)
	if not noted_info(chat_id, message_id, containerId, containerName):
		return
	try:
		result, markup, gathered = _info_screen(containerId, containerName)
	except host_registry.HostUnavailable as e:
		debug(f"The /info of {containerName} stays as it was: {e.reason}")
		return
	# Reading it takes a second or two: looked at again.
	if gathered is not None and noted_info(chat_id, message_id, containerId, containerName):
		note_info(chat_id, message_id, containerId, containerName, gathered)
		edit_message_text(result, chat_id, message_id, reply_markup=markup,
						gone=lambda: not noted_info(chat_id, message_id, containerId, containerName))

def _info_key(chat_id, message_id):
	return f"info_{chat_id}_{message_id}"

def note_info(chat_id, message_id, ref, name, gathered):
	"""
	What the /info on a message says, and of which container: to say it again
	with the new mode when its button is pressed, without gathering it all a
	second time, and to know whether it is still there when something slow ends.
	"""
	write_cache_item(_info_key(chat_id, message_id), {**gathered, "of": [ref_host(ref), name]})
	# Its buttons repaint this message, and each press would otherwise ask the
	# daemon for a name that is already known here, or not find the ones it
	# names once they are recreated.
	save_container_refs(chat_id, message_id, [(ref, name)] + [other for refs in gathered.get("refs", {}).values() for other in refs.values()])

def noted_info(chat_id, message_id, ref, name):
	"""
	What note_info kept, if the message still shows the /info of that container.
	False when it shows something else by now, and None when nothing is known.
	"""
	noted = read_cache_item(_info_key(chat_id, message_id))
	if not isinstance(noted, dict):
		return None
	# One from before it said of which: by its name.
	return noted if noted.get("of", [ref_host(ref), noted.get("name")]) == [ref_host(ref), name] else False

def forget_info(chat_id, message_id):
	"""
	For a message something else is about to be painted on. That there was one
	is remembered: with nothing kept, as after a week, its buttons still work.
	"""
	if read_cache_item(_info_key(chat_id, message_id)) is not None:
		write_cache_item(_info_key(chat_id, message_id), {"of": None})

def clear_info_cache(chat_id, message_id):
	delete_cache_item(_info_key(chat_id, message_id))
	clear_trail(chat_id, message_id)

# The button of each update mode, by mode and by the letter a callback
# carries for it: "n" is None, the default, which announces what it finds.
UPDATE_MODE_BUTTONS = {None: "button_updates_notify", "auto": "button_updates_auto", "ignore": "button_updates_ignore"}
UPDATE_MODE_CODES = {"n": None, "a": "auto", "i": "ignore"}

def update_mode_code(mode):
	return next(code for code, value in UPDATE_MODE_CODES.items() if value == mode)

# The same for which events are announced: everything, problems, quiet. With
# letters no update mode uses: a list in /settings is replaced by the other
# kind in the same message, and a tap meant for the old one then expires
# instead of setting something else on the new one.
NOTIFICATION_LEVEL_BUTTONS = {None: "button_notifications_all", "problems": "button_notifications_problems",
							  "none": "button_notifications_none"}
NOTIFICATION_LEVEL_CODES = {"e": None, "p": "problems", "q": "none"}

def notification_level_code(level):
	return next(code for code, value in NOTIFICATION_LEVEL_CODES.items() if value == level)

def _info_actions(ref, status, own):
	"""What can be done with a container in that state, in a row. With the bot itself, only reading its log."""
	act = lambda action, key, style=None: InlineKeyboardButton(get_text(key), callback_data=f"act|{action}|{ref}", style=style)
	row = []
	if own:
		pass
	elif status in ("exited", "dead", "created", "paused"):
		row.append(act("run", START_BUTTONS.get(status, "button_start"), buttons.GREEN))
	else:
		row += [act("stop", "start_cmd_stop"), act("restart", "start_cmd_restart")]
	return row + [InlineKeyboardButton(get_text("start_cmd_logs"), callback_data=f"infoLogs|{ref}")]

def info_markup(ref, has_update, can_start, updates, notifications=None, status=None, own=False):
	"""
	The buttons under a container's /info.

	What the update check does with it is a button rather than a line of the
	text, the way /settings shows its values: it says how it is set, and a
	tap moves it on to the next, as in the list in /settings. The button
	carries the mode it sets rather than "next", so a double tap lands once.

	`updates` is (mode, label, the mode a tap sets), or None for an /info that
	could not be gathered, and `notifications` the same for the level. `status`
	is its state, for what can be done with it; without one, what `can_start` says.
	"""
	markup = InlineKeyboardMarkup(row_width=1)
	if status:
		markup.row(*_info_actions(ref, status, own))
		can_start = False
	if has_update:
		markup.add(InlineKeyboardButton(get_text("button_update"), callback_data=f"confirmUpdate|{ref}", style=buttons.BLUE))
	if can_start:
		markup.add(InlineKeyboardButton(get_text(can_start if isinstance(can_start, str) else "button_start"), callback_data=f"run|{ref}", style=buttons.GREEN))
	if updates is not None:
		mode, label, following = updates
		markup.add(InlineKeyboardButton(
			get_text("button_info_updates", "🏷️" if label else "🤖", get_text(UPDATE_MODE_BUTTONS[mode])),
			callback_data=f"infoSetUpdates|{update_mode_code(following)}|{ref}", style=UPDATE_MODE_STYLES[mode]))
	if notifications is not None:
		level, label, following = notifications
		markup.add(InlineKeyboardButton(
			get_text("button_info_notifications", "🏷️" if label else "🤖", get_text(NOTIFICATION_LEVEL_BUTTONS[level])),
			callback_data=f"infoSetNotifications|{notification_level_code(following)}|{ref}", style=NOTIFICATION_LEVEL_STYLES[level]))
	# Back to where it was opened from. With only a way to close there was
	# none, and opened from /start it was given the Back of /start, which goes
	# past the list: looking at the next container meant starting over.
	return _add_navigation(markup, "infoBack")

def live_info(ref, found=None):
	"""
	A container's /info buttons as it is now: (container, markup, mode,
	label, pending), or None when it is gone.

	From one inspect and the cache, without gathering /info again: that is a
	reading of its stats, a second or two, for buttons that only need to know
	whether it is stopped and has an update waiting. `found` is the
	(owner, container) a caller has just looked up, which spares the inspect.
	"""
	owner, container = found or find_container(ref)
	if container is None:
		return None
	host_id = owner.host_id
	mode, label = update_mode(host_id, container.name, container.labels)
	image = container_image(container)
	# Read as gather_container_info reads it, or the button could go while the
	# text above it still offers the update.
	pending = mode != "ignore" and read_container_update_status(image, container.name, host_id) is True
	level, level_label = notification_level(host_id, container.name, container.labels)
	markup = info_markup(ref, pending, START_BUTTONS.get(container.status, container.status in ("exited", "dead", "created")),
						 (mode, label, next_update_mode(host_id, mode, image)),
						 (level, level_label, NEXT_NOTIFICATION_LEVEL[level]),
						 status=container.status, own=is_own_container(host_id, container.id, container.name))
	return container, markup, mode, label, pending

def live_info_markup(ref):
	"""The /info buttons of a container as it is now, or None when it is gone."""
	state = live_info(ref)
	return state[1] if state else None

def repaint_info(call_id, chat_id, message_id, ref, alert=None, found=None):
	"""
	Repaints an /info once its update button was pressed: its buttons, and
	its text too, from what /info gathered, so both agree on whether an
	update is waiting —choosing "do not check" takes it away from both—, on
	the versions it would bring and on when it was last checked.
	"""
	state = live_info(ref, found)
	if state is None:
		answer_callback_quietly(call_id, text=_fit_alert(alert), show_alert=bool(alert))
		return
	container, markup, mode, label, pending = state
	gathered = noted_info(chat_id, message_id, ref, container.name)
	if gathered is False:
		# On to something else meanwhile, another container's /info it can be:
		# with these buttons on it, stopping that one would have stopped this.
		answer_callback_quietly(call_id, text=_fit_alert(alert), show_alert=bool(alert))
		return
	if gathered is None:
		# Under the reference the buttons now carry: pressed after the container
		# is recreated again, the name is still known, and found on its host as
		# it was this time. Without it, that press said it did not exist.
		save_container_refs(chat_id, message_id, [(ref, container.name)])
		repaint_markup(call_id, chat_id, message_id, markup, alert)
		return
	host_id = ref_host(ref)
	gathered.update(update_mode=mode, update_mode_label=label, has_update=pending,
					update_versions=store.update_versions(host_id, container.name),
					last_check_at=last_check_moment(host_id, container.name))
	note_info(chat_id, message_id, ref, container.name, gathered)
	edit_message_text(render_container_info(gathered), chat_id, message_id, reply_markup=markup,
					gone=lambda: not noted_info(chat_id, message_id, ref, container.name))
	answer_callback_quietly(call_id, text=_fit_alert(alert), show_alert=bool(alert))

ALERT_MAX_LENGTH = 200

def _fit_alert(alert):
	"""
	Telegram refuses an alert over 200 characters, and the tap then shows
	nothing at all. A container name is the part that can run long.
	"""
	if alert and len(alert) > ALERT_MAX_LENGTH:
		return alert[:ALERT_MAX_LENGTH - 1] + "…"
	return alert

def repaint_markup(call_id, chat_id, message_id, markup, alert=None):
	"""
	Puts `markup` on a message straight away and answers the press, with an
	alert when there is something to say.

	Synchronous, like the update toggles, so the tap shows its effect before
	the next one. Telegram refuses an identical keyboard ("message is not
	modified"), which a second tap on the same choice asks for: nothing to
	report.
	"""
	try:
		edit_message_reply_markup_sync(chat_id, message_id, reply_markup=markup)
	except Exception as e:
		debug(f"Could not repaint the buttons of message {message_id}: {e}")
	answer_callback_quietly(call_id, text=_fit_alert(alert), show_alert=bool(alert))

# How many of the things a prune would delete are named before asking.
PRUNE_SHOWN = 15

def _confirm_prune_action(prune_type, host_id=None):
	"""
	Asks for confirmation before pruning, naming the host when there is more
	than one, and what would go: this deletes things and there is no undo.
	"""
	host_id = host_id or host_registry.local_host_id()
	# Callers pass either "images" or "Images"; the callback name is capitalised.
	kind = prune_type.capitalize()
	try:
		owner = manager(host_id)
		unused = owner.prune_preview(kind.lower())
	except (host_registry.HostUnavailable, requests.exceptions.ConnectionError) as e:
		host_is_silent(host_id, getattr(e, "reason", None) or e)
		return
	named_too = kind == "Volumes" and owner.prunes_named_volumes()
	question = get_text("confirm_prune_volumes_named" if named_too else f"confirm_prune_{kind.lower()}")
	if unused is not None:
		if not unused.count:
			dead_end(f'{host_label(host_id)}{get_text("prune_nothing", get_text(f"button_{kind.lower()}"))}')
			return
		about, _, warned = question.partition("\n\n")
		named = unused.names[:PRUNE_SHOWN] + ([get_text("info_more", unused.count - PRUNE_SHOWN)] if len(unused.names) > PRUNE_SHOWN else [])
		total = (get_text("prune_total", unused.count) if unused.size is None
				else get_text("prune_total_size", unused.count, human_bytes(unused.size)))
		question = "\n".join(filter(None, (about, bullets(named) if named else "", total))) + f"\n\n{warned}"
	markup = question_keyboard(InlineKeyboardButton(
		get_text("button_confirm"), callback_data=f"prune|prune{kind}|{host_id}", style=buttons.RED))
	send_message(message=f'{host_label(host_id)}{question}', reply_markup=markup)


def confirm_prune(prune_type, host_id=None):
	"""Asks for confirmation before pruning one kind of object on one host."""
	_confirm_prune_action(prune_type, host_id)

def confirm_delete(containerId, containerName):
	debug(f"Running command: confirm_delete for container {containerName}")
	markup = create_confirm_keyboard(f"delete|{containerId}", "button_confirm_delete", style=buttons.RED)
	question = get_text("confirm_delete", containerName)
	if store.has_container_settings(ref_host(containerId), containerName):
		question += get_text("confirm_delete_settings")
	send_message(message=f'{host_label(ref_host(containerId))}{question}', reply_markup=markup)

def forget_container(host_id, name):
	"""
	Forgets what the bot keeps about a container deleted from the bot.

	Straight away, without the wait the cleanup after each check gives the
	ones that disappear on their own: removing it from here says it is not
	coming back. Its update state too, which nothing else ever cleared and
	would have been taken up by the next container given its name.
	"""
	store.forget_container_settings(host_id, name)
	store.forget_update_status(host_id, name)

# What the button that starts a container says, when it is not "start".
START_BUTTONS = {"paused": "button_logs_resume"}

def _status_now(containerId):
	"""A container's state, or None when it cannot be asked: whoever wants to know goes on without it."""
	try:
		return manager_for(containerId).client.containers.get(ref_id(containerId)).status
	except Exception as e:
		debug(f"Could not read the state of {containerId}: {e}")
		return None

def ask_command(userId, containerId, containerName, back_callback=PREVIOUS_SCREEN):
	debug(f"Running command: ask_command for container {containerName}")
	status = _status_now(containerId)
	if status in ("exited", "dead", "created", "paused"):
		# Before asking for a command that Docker is going to refuse.
		dead_end(f'{host_label(ref_host(containerId))}{get_text("exec_not_running", containerName)}', back=back_callback, answers=[
			InlineKeyboardButton(get_text(START_BUTTONS.get(status, "button_start")), callback_data=f"run|{containerId}", style=buttons.GREEN)])
		return
	x = send_message(message=f'{host_label(ref_host(containerId))}{typed_prompt("prompt_enter_command", containerName)}',
					reply_markup=question_keyboard(back_callback=back_callback))
	if x:
		save_command_request_state(userId, containerId, containerName, x.message_id)

def confirm_execute_command(containerId, containerName, command):
	debug(f"Running command: confirm_exec for container {containerName} with command [{command}]")
	commandId = save_command_cache(command)
	markup = create_confirm_keyboard(f"exec|{containerId}|{commandId}", "button_confirm", f"execBack|{containerId}|{commandId}")
	send_message(message=f'{host_label(ref_host(containerId))}{get_text("confirm_exec", containerName, html.escape(command))}',
				reply_markup=markup)

# How long a typed /exec waits for its result before saying it is still
# running. The SDK reads an exec's output with no time limit —the client's
# timeout does not reach it— so a `ping` without -c held the button's worker
# for good, and eight of them left the bot deaf.
EXEC_WAIT_SECONDS = 60
# How much output goes in the message. Past it the whole output goes as a
# file: in messages, 5 MB of log was some 1500 of them, rate-limited, with
# every other notification queued behind.
EXEC_OUTPUT_INLINE = 3500
# The command is shown too, and shares the message's 4096 characters with the
# output: a long one pushed the first message over and it was lost.
EXEC_COMMAND_SHOWN = 300
# The end of a log /logs asks Docker for, and how much of it the message
# shows: with its heading and its footer it has to stay under Telegram's 4096.
LOGS_TAIL_LINES = 200
LOGS_SHOWN = 3500
# /logs follows the log for a while, as `tail -f` does. Telegram documents no
# limit for edits, but they count as messages: one a second in a chat, twenty
# a minute in a group, and a bot that edited every 0.8 s was shut out for
# minutes. Every 5 s is at most twelve a minute, with one followed per chat.
LOGS_FOLLOW_EVERY = 5
LOGS_FOLLOW_FOR = 30
# The most of a log /logfile sends, under the 50 MB Telegram accepts.
LOGFILE_MAX_BYTES = 45 * 1024 * 1024


def execute_command(containerId, containerName, command, show_output=True, wait=True, on_result=None):
	"""
	Runs a command in a container, on a thread of its own.

	With `wait`, which is how a typed /exec behaves, the caller waits up to
	EXEC_WAIT_SECONDS and then says the command is still running; the result
	follows whenever it finishes. A scheduled exec does not wait at all: run in
	line, a long one made the scheduler skip the minutes after it, and one that
	never ended stopped every other task for good.

	`show_output` is a scheduled task's setting: True sends the result,
	False nothing, and SHOW_OUTPUT_FAILURES only a failure or a command that
	printed something. `on_result` is told how it ended: (output, exit code),
	or None when it could not be run.
	"""
	debug(f"Running command: exec for container {containerName} with command [{command}]")
	# The thread answers where the command was asked from, not in the group.
	context_chat = getattr(_reply_context, "chat_id", None)
	context_thread = getattr(_reply_context, "thread_id", None)
	# And on the message that asked, whichever speaks first: the result or the
	# notice that it is still running. After the notice the result is sent, as
	# it says it will be: it may be hours later, with the question far above.
	# A scheduled one asks nothing: Run now goes on with its message.
	asked_on = take_vacant_message() if show_output and wait else None
	pressed = getattr(_reply_context, "pressed", None)
	if asked_on and pressed:
		# Without its buttons meanwhile: it is running already.
		edit_message_text(pressed["text"], *asked_on)
	lock = threading.Lock()
	answered = threading.Event()

	def run():
		if context_chat is not None:
			set_reply_context(context_chat, context_thread)
		try:
			try:
				result = manager_for(containerId).execute_command(
					container_id=ref_id(containerId), container_name=containerName, command=command)
			except Exception as e:
				error(f"Error executing command [{command}] in container {containerName}. Error: [{e}]")
				result = None
			with lock:
				answered.set()
				if show_output:
					failed = exec_failed(result)
					if asked_on:
						# A failure is not painted on it: it makes a sound.
						(delete_message if failed else leave_message)(asked_on[1], asked_on[0])
					with sounding(True) if failed else contextlib.nullcontext():
						_send_exec_result(containerId, containerName, command, result,
							only_failures=show_output == SHOW_OUTPUT_FAILURES)
			if on_result:
				try:
					on_result(result)
				except Exception as e:
					error(f"Error noting how the command in {containerName} ended: [{e}]")
		finally:
			drop_vacant_message()
			clear_reply_context()

	threading.Thread(target=run, name=f"exec-{containerName}", daemon=True).start()
	if not wait or not show_output:
		return
	if answered.wait(EXEC_WAIT_SECONDS):
		return
	# Under the lock, so the notice cannot land after a result that arrived
	# just as the wait ran out.
	with lock:
		if not answered.is_set():
			if asked_on:
				leave_message(asked_on[1], asked_on[0])
				asked_on = None
			send_message(message=f'{host_label(ref_host(containerId))}{get_text("exec_still_running", containerName)}')


def exec_failed(result):
	"""
	Whether an exec that ended in `result`, the (output, exit code) or None of
	_send_exec_result, went wrong. None is also what the SDK leaves when it
	could not read the code: not a failure the user should be told about.
	"""
	return result is None or result[1] not in (0, None)


def _send_exec_result(containerId, containerName, command, result, only_failures=False):
	"""
	Reports how an exec went: `result` is the (output, exit code) the manager
	returned, or None when the command could not be run at all.

	`only_failures` keeps quiet about a command that ended well without
	printing anything: a check run every few minutes that only speaks when
	something is wrong sent a "ran correctly" each time.
	"""
	label = host_label(ref_host(containerId))
	if result is None:
		send_message(message=f'{label}{failure_text("error_executing_command_container", html.escape(command), containerName)}')
		return
	output, exit_code = result
	failed = exec_failed(result)
	if only_failures and not failed and not output.strip():
		debug(f"Command [{command}] in container {containerName} ended well without output: not reported")
		return
	if not output:
		# Without output, the "ran correctly" text was also shown for a
		# command that had failed.
		output = get_text("exec_no_output") if failed else get_text("command_executed_without_output")
	shown = telegram_head(command, EXEC_COMMAND_SHOWN)
	if shown != command:
		shown += "…"
	# The file, when there is one, has it as it came.
	readable = plain_log(output)
	inline = telegram_head(readable, EXEC_OUTPUT_INLINE)
	message = f'{label}{get_text("executed_command", containerName, html.escape(shown), html.escape(inline))}'
	if failed:
		message += f'\n\n{get_text("exec_exit_code", str(exit_code))}'
	send_message(message=message)
	if inline != readable:
		send_document(document=get_temporal_file(output, f"exec_{containerName}"),
					caption=f'{label}{get_text("exec_output_attached", containerName)}')

def comparison_message(containerId, containerName, comparison):
	"""
	The comparison shown before an update or a tag change is confirmed: the
	container, and under it what comparison_body says about the new image.
	One builder for both, so a change is made once.
	"""
	return f"{host_label(ref_host(containerId))}{title(f'📦 {html.escape(str(containerName))}')}\n{comparison_body(comparison)}"


def confirm_change_tag(containerId, containerName, tag):
	debug(f"Running command: confirm_change_tag for container {containerName} to tag {tag}")

	# Show loading message
	loading_msg = send_message(message=get_text("fetching_image_data"))

	# Get detailed comparison
	comparison = get_image_comparison(containerId, containerName, new_tag=tag)

	# What comes next is painted on it
	if loading_msg:
		leave_message(loading_msg.message_id)

	# The same buttons with or without the comparison. The fallback built
	# its own and showed "Yes, change to $1", the tag never filled in.
	markup = question_keyboard(InlineKeyboardButton(
		get_text("button_confirm_change_tag", tag), callback_data=f"changeTag|{containerId}|{tag}", style=buttons.GREEN))

	if not comparison:
		# Fallback to simple confirmation if comparison fails. The tag is
		# escaped in the text only: it comes from whatever registry the image
		# names, and the callback needs it exactly as it is.
		send_message(message=f'{host_label(ref_host(containerId))}{get_text("confirm_change_tag", containerName, html.escape(tag))}',
					reply_markup=markup)
		return

	message = comparison_message(containerId, containerName, comparison)
	send_message(message=message, reply_markup=markup)

# How many tags like the one in use are offered before asking for all of them,
# and how many at most: Telegram takes a hundred buttons.
TAGS_LIKE_SHOWN = 24
TAGS_SHOWN = 90

def tag_variant(tag):
	"""
	What a tag says besides its version: ("alpine",) for `8.6.10-alpine3.23`.
	Two with the same are the same image in another version. The hash of a
	commit is part of the version.
	"""
	words = [re.sub(r"\d+", "", token) for token in re.split(r"[-_.+]", tag.lower()) if not re.fullmatch(r"[0-9a-f]{7,}", token)]
	return tuple(word for word in words if word not in ("", "v", "latest"))

def tags_like(tags, current):
	"""The tags of the same variant as `current`: the ones without a version first, and then from the newest."""
	def order(tag):
		version = re.match(r"v?(\d+(?:\.\d+)*)", tag)
		numbers = [int(number) for number in version[1].split(".")] if version else []
		return bool(version), [-number for number in numbers] + [1], len(tag), tag
	variant = tag_variant(current)
	return sorted((tag for tag in tags if tag_variant(tag) == variant), key=order)

def image_tag(image):
	"""The tag an image is named with, "latest" when it names none, or None when it is pinned to a digest."""
	if "@" in image or image.startswith("sha256:"):
		return None
	name = image.rsplit("/", 1)[-1]
	return name.partition(":")[2] or "latest"

def change_tag_container(containerId, containerName, every=False):
	"""Offers the tags a container's image can be changed to: the ones like its own, or `every` one."""
	try:
		markup = InlineKeyboardMarkup(row_width=button_columns())
		container = manager_for(containerId).client.containers.get(ref_id(containerId))
		image = container.attrs['Config']['Image']
		repo = image_repository(image)
		tags = get_docker_tags(repo, ref_host(containerId))

		if not tags:
			error(f"Could not get tags for image {repo}")
			dead_end(f'{host_label(ref_host(containerId))}{get_text("error_getting_tags", repo)}')
			return

		current = image_tag(image)
		alike = tags_like(tags, current) if current and not every else []
		if len([tag for tag in alike if tag != current]) > 0:
			shown = alike[:TAGS_LIKE_SHOWN]
			if current in alike and current not in shown:
				shown.append(current)
		else:
			shown = sort_tags_newest_first(tags)[:TAGS_SHOWN]
		botones = []
		for tag in shown:
			callback_data = f"confirmChangeTag|{containerId}|{tag}"
			if len(callback_data) <= 64:
				botones.append(buttons.choice_button(tag, tag == current, callback_data))
			else:
				warning(f"Tag name too long for container {containerName}: {tag}")

		markup.add(*botones)
		if not every and len(shown) < min(len(tags), TAGS_SHOWN):
			markup.row(InlineKeyboardButton(get_text("button_tags_all", min(len(tags), TAGS_SHOWN)), callback_data=f"tagsAll|{containerId}"))
		_add_navigation(markup, f"changeTagContainer|{containerId}" if every else picker_again("ChangeTag", containerId))
		send_message(message=f'{host_label(ref_host(containerId))}{get_text("change_tag", containerName, html.escape(image))}',
					reply_markup=markup)
	except Exception as e:
		error(f"Error changing tag for container {containerName}. Error: [{e}]")
		dead_end(f'{host_label(ref_host(containerId))}{failure_text("error_changing_tag", containerName)}')

def get_image_comparison(containerId, containerName, new_tag=None):
	"""
	Get detailed comparison between current and new image.

	Args:
		containerId: Container ID
		containerName: Container name
		new_tag: Optional new tag to compare against. If None, pulls the same tag to check for updates.

	Returns:
		dict with comparison information or None if error
	"""
	try:
		owner = manager_for(containerId)
		container = owner.client.containers.get(ref_id(containerId))
		current_image = container.image
		current_tag = container.attrs['Config']['Image']

		# Current image info
		current_digest = current_image.id.replace('sha256:', '')[:12]
		current_size = current_image.attrs.get('Size', 0)
		current_created = current_image.attrs.get('Created', '')

		# Determine what image to pull for comparison
		if new_tag:
			# Changing tag: use the new tag
			tag_to_pull = f"{image_repository(current_tag)}:{new_tag}"
		else:
			# Checking for update: pull the same tag
			tag_to_pull = current_tag

		# Pull new image (without applying to container)
		debug(f"Pulling image {tag_to_pull} for comparison")
		new_image = pull_image(owner.client, tag_to_pull, container)

		# New image info
		new_digest = new_image.id.replace('sha256:', '')[:12]
		new_size = new_image.attrs.get('Size', 0)
		new_created = new_image.attrs.get('Created', '')

		# Calculate differences
		has_update = current_digest != new_digest \
			and not same_running_manifest(owner.client, container, current_image.id, new_image)
		size_diff = new_size - current_size

		# Dates: the day each image was built, and how old the new one is,
		# which is what the comparison says of it.
		from datetime import datetime, timezone
		new_age_days = new_created_at = None
		try:
			current_date = datetime.fromisoformat(current_created.replace('Z', '+00:00'))
			new_date = datetime.fromisoformat(new_created.replace('Z', '+00:00'))
			current_date_str = current_date.strftime('%Y-%m-%d')
			new_date_str = new_date.strftime('%Y-%m-%d')
			days_diff = (new_date - current_date).days
			new_age_days = max(0, (datetime.now(timezone.utc) - new_date).days)
			new_created_at = new_date.timestamp()
		except Exception:
			current_date_str = get_text('update_date_unknown')
			new_date_str = get_text('update_date_unknown')
			days_diff = 0

		# Format size difference
		if size_diff > 0:
			size_diff_str = f"+{sizeof_fmt(size_diff)}"
		elif size_diff < 0:
			size_diff_str = f"-{sizeof_fmt(abs(size_diff))}"
		else:
			size_diff_str = get_text('update_no_size_change')

		# Build registry URL
		registry_url, registry_name = build_registry_url(tag_to_pull)

		# What each one is, by the number its image declares.
		current_version = running_version(ref_host(containerId), container)
		new_version = available_version(new_image, tag_to_pull)
		new_labels = ((new_image.attrs or {}).get('Config') or {}).get('Labels') or {}

		# Keep the pulled image cached locally so that the subsequent update
		# (or change-tag) operation does not need to re-download it.

		return {
			'has_update': has_update,
			'current_tag': current_tag,
			'new_tag': tag_to_pull,
			'current_digest': current_digest,
			'current_size': sizeof_fmt(current_size),
			'new_digest': new_digest,
			'new_size': sizeof_fmt(new_size),
			'size_diff': size_diff_str,
			'current_date': current_date_str,
			'new_date': new_date_str,
			'days_diff': days_diff,
			'new_age_days': new_age_days,
			'new_created_at': new_created_at,
			'size_delta': size_diff,
			'registry_url': registry_url,
			'registry_name': registry_name,
			'current_version': current_version,
			'new_version': new_version,
			'release_notes_url': release_notes_url(new_labels.get('org.opencontainers.image.source'), new_version),
		}
	except Exception as e:
		error(f"Error getting update comparison for {containerName}: {e}")
		return None


def build_registry_url(image_tag):
	"""
	Build registry URL for an image (Docker Hub, GitHub Container Registry, etc.).
	Returns tuple (url, registry_name) or (None, None) if unknown.
	"""
	try:
		# Docker Hub decided the way Docker decides it. Two components without
		# a dot used to mean Docker Hub here, so `nas:5000/app` linked to a
		# Docker Hub page that does not exist; and `docker.io/library/nginx`,
		# three components, linked nowhere.
		registry, repository = split_registry(image_repository(image_tag))
		if registry is None:
			if repository.startswith("library/"):
				repository = repository[len("library/"):]
			image_tag = repository
		elif registry == "localhost" or ":" in registry or "." not in registry:
			# A registry of the user's own: there is no public page to link.
			return (None, None)
		parts = image_tag.split('/')

		# Check if it's a Docker Hub image
		if registry is None and len(parts) <= 2:
			if len(parts) == 1:
				# Official image - use /_/ format
				repo_with_tag = parts[0]
				repo = repo_with_tag.split(':')[0]
				return (f"https://hub.docker.com/_/{repo}", "Docker Hub")
			else:
				# User image - use /r/namespace/repo format
				namespace = parts[0]
				repo_with_tag = parts[1]
				repo = repo_with_tag.split(':')[0]
				return (f"https://hub.docker.com/r/{namespace}/{repo}", "Docker Hub")

		# GitHub Container Registry (ghcr.io)
		elif len(parts) >= 2 and parts[0] == 'ghcr.io':
			# ghcr.io/owner/repo -> https://github.com/owner/repo/pkgs/container/repo
			# The image can have a path of its own under the repository, and
			# it is all part of the name of the package.
			owner = parts[1]
			package = '/'.join(parts[2:] or parts[1:]).split(':')[0]
			return (f"https://github.com/{owner}/{package.split('/')[0]}/pkgs/container/{package.replace('/', '%2F')}", "GitHub")

		# Google Container Registry (gcr.io)
		elif len(parts) >= 2 and parts[0] in ['gcr.io', 'us.gcr.io', 'eu.gcr.io', 'asia.gcr.io']:
			# gcr.io/project/image -> https://gcr.io/project/image
			image_path = '/'.join(parts[1:]).split(':')[0]
			return (f"https://{parts[0]}/{image_path}", "Google Container Registry")

		# Quay.io
		elif len(parts) >= 2 and parts[0] == 'quay.io':
			# quay.io/namespace/repo -> https://quay.io/repository/namespace/repo
			namespace = parts[1]
			repo_with_tag = parts[2] if len(parts) > 2 else parts[1]
			repo = repo_with_tag.split(':')[0]
			return (f"https://quay.io/repository/{namespace}/{repo}", "Quay.io")

		# Amazon ECR Public
		elif len(parts) >= 2 and 'public.ecr.aws' in parts[0]:
			# public.ecr.aws/namespace/repo -> https://gallery.ecr.aws/namespace/repo
			namespace = parts[1]
			repo_with_tag = parts[2] if len(parts) > 2 else parts[1]
			repo = repo_with_tag.split(':')[0]
			return (f"https://gallery.ecr.aws/{namespace}/{repo}", "Amazon ECR Public")

		else:
			# Unknown registry
			return (None, None)
	except:
		return (None, None)

def confirm_update(containerId, containerName):
	debug(f"Running command: confirm_update for container {containerName}")

	# Show loading message
	loading_msg = send_message(message=get_text("fetching_image_data"))

	# Get detailed comparison
	comparison = get_image_comparison(containerId, containerName)

	# What comes next is painted on it
	if loading_msg:
		leave_message(loading_msg.message_id)

	if not comparison:
		# Fallback to simple confirmation if comparison fails
		markup = create_confirm_keyboard(f"update|{containerId}", "button_confirm_update")
		send_message(message=f'{host_label(ref_host(containerId))}{get_text("confirm_update", containerName)}',
					reply_markup=markup)
		return

	# Check if images are identical (no update available)
	if comparison['current_digest'] == comparison['new_digest']:
		# Same image, no update needed - save to cache as updated
		image_with_tag = comparison['current_tag']
		save_container_update_status(image_with_tag, containerName, False, ref_host(containerId))
		# With the way back: opened from a list, the others in it still wait.
		dead_end(f'{host_label(ref_host(containerId))}{get_text("already_updated", containerName)}')
		return

	message = comparison_message(containerId, containerName, comparison)

	markup = create_confirm_keyboard(f"update|{containerId}", "button_confirm_update")
	send_message(message=message, reply_markup=markup)

def confirm_update_selected(chatId, messageId):
	containers, selected = load_update_data(chatId, messageId)
	if not containers or not selected:
		dead_end(get_text("update_list_expired"), back=None)
		return
	# Build id -> name map from cached containers (list of [id, name] pairs)
	id_to_name = {cid: cname for cid, cname in containers}
	# If only one container is selected, show the detailed comparison view
	if len(selected) == 1:
		container_id = next(iter(selected))
		container_name = id_to_name.get(container_id)
		if container_id and container_name:
			# The list is kept: Back from the confirmation returns to it.
			confirm_update(container_id, container_name)
			return
	# The list can span hosts, and the same name on two of them is two
	# different updates: the confirmation has to say which is which.
	containersToUpdate = by_host([(ref_host(cid), container_line(id_to_name.get(cid, cid)))
								for cid in selected_in_order(containers, selected)])
	markup = create_confirm_keyboard(f"updateAsked|{messageId}|{ticked_code(selected)}", "button_confirm_update")
	# A selection across a dozen hosts can name more than fits one message.
	send_split_message(get_text("confirm_update_all", containersToUpdate), reply_markup=markup)

# Telegram refuses a keyboard of more than about a hundred buttons, and with it
# the whole message: a big release day across a dozen hosts lost the
# announcement. A longer list is shown a page at a time, with room to spare for
# the navigation and the fixed rows.
UPDATE_KEYBOARD_PAGE_SIZE = 80


def update_keyboard_page(container_available, page):
	"""`page` held inside the pages the list has, so a stale one still shows something."""
	pages = max(1, -(-len(container_available) // UPDATE_KEYBOARD_PAGE_SIZE))
	try:
		page = int(page)
	except (TypeError, ValueError):
		page = 0
	return min(max(page, 0), pages - 1), pages


def page_of(container_available, reference):
	"""The page a reference is on, for repainting the one that was just tapped."""
	for index, (cid, _cname) in enumerate(container_available):
		if cid == reference:
			return index // UPDATE_KEYBOARD_PAGE_SIZE
	return 0


def spans_hosts(pairs):
	"""Whether a list of [reference, name] has containers of more than one host."""
	return len({ref_host(ref) for ref, _name in pairs}) > 1

def _toggles(pairs, selected, action_type, page):
	"""The buttons that tick the containers of a page of a list, in its order."""
	start = page * UPDATE_KEYBOARD_PAGE_SIZE
	return [buttons.container_button("✅" if ref in selected else "➕", name, f"toggle{action_type}|{ref}")
			for ref, name in pairs[start:start + UPDATE_KEYBOARD_PAGE_SIZE]]

def build_generic_keyboard(container_available, selected_containers, originalMessageId, action_type, page=0, at_once=False):
	"""Generic keyboard builder for the multi-select update flow.

	container_available: list of [id, name] pairs.
	selected_containers: set of container IDs.
	page: which page to show when the list does not fit one keyboard. The
	selection and the fixed buttons always cover the whole list.
	at_once: whether they were all selected in one tap; see save_update_data.
	"""
	markup = InlineKeyboardMarkup(row_width=button_columns())
	page, pages = update_keyboard_page(container_available, page)
	# A list that spans machines has them in its text, under each host: here,
	# all together, each had to carry the name of its own.
	if not spans_hosts(container_available):
		markup.add(*_toggles(container_available, selected_containers, action_type, page))

	# Only when there is more than one page, so an ordinary list reads as it
	# always has.
	if pages > 1:
		markup.row(*buttons.page_row(page, pages, lambda to: f"page{action_type}|{to}"))

	# Marking all stays, for when unticking one is quicker than ticking all
	# but one; with something ticked it becomes the button that updates it.
	# Below, updating everything takes one tap less than marking all and then
	# updating, and is there whatever is ticked.
	#
	# What was ticked one by one is updated with no question: each was chosen
	# already, and its name says what changes. It says which they are, for no
	# other to go with them. What takes a single tap asks, this too after
	# marking all: it is painted where that was, and a slow double tap there
	# would have updated everything.
	if selected_containers:
		update = f"confirm{action_type}Selected|{originalMessageId}" if at_once else f"updateTicked|{ticked_code(selected_containers)}"
		markup.row(InlineKeyboardButton(get_text("button_update_selected", len(selected_containers)),
										callback_data=update, style=buttons.BLUE))
	else:
		markup.row(InlineKeyboardButton(get_text("button_mark_all"), callback_data=f"toggle{action_type}All"))
	# Always side by side, one row: with a single column add() would stack
	# them, and the last row is where the fixed buttons are expected to be.
	markup.row(InlineKeyboardButton(get_text("button_update_all"), callback_data=f"{action_type.lower()}Everything|{originalMessageId}"),
				InlineKeyboardButton(get_text("button_close"), callback_data="cerrar"))
	return markup

def count_actionable_buttons(markup):
	"""
	Number of container/project buttons in a menu keyboard, ignoring the last
	row (which always holds the fixed cancel/close/back buttons). Zero means the
	menu has nothing left to act on.
	"""
	rows = markup.keyboard or []
	# The page buttons act on nothing: counted, an emptied list never closed.
	# Nor does the button for the whole project stand for something left to
	# do: counted, a project with every container acted on never went back to
	# the list.
	return sum(1 for row in rows[:-1] for button in row
			if button.callback_data and not _acts_on_no_container(str(button.callback_data)))


def _acts_on_no_container(callback_data):
	name = callback_data.split("|", 1)[0]
	return name in ("pickPage", "openProject") or name.endswith("WholeProject")


def picker_page_key(chat_id, message_id):
	"""Cache key for the page a container picker is showing."""
	return f"picker_page_{chat_id}_{message_id}"

# The most containers a list shows with its projects folded in it: the ones that
# would also fit under a message, for where they cannot be in the text.
FOLDED_MAX = UPDATE_KEYBOARD_PAGE_SIZE

def picker_screen(containers, action_type, marked_names=None, host_id=None, back_to_hosts=False, page=None, acted=(), project=None):
	"""
	The list of a command's containers: its text, its keyboard, and the
	containers in it. Each Compose project is a part of the text that unfolds,
	with its containers inside, and the ones on their own are the keyboard.

	With more than FOLDED_MAX a project is a button to a screen of its own, and
	the list goes a page at a time: Telegram refuses a keyboard of more than
	about a hundred buttons, and the message with it.

	Args:
		containers: The host's containers, all of them: offered_containers picks
			the ones the action is offered for
		action_type: One of PICKER_ACTIONS
		marked_names: Optional set of container names already acted upon in a
			multi-action session; see acted_on
		back_to_hosts: Whether the list was reached by choosing a host, and
			so offers going back to that choice
		page: The page shown. Left out, the first, or the one of what was
			acted on
		acted: The containers acted on, by name or by reference, whose
			projects are unfolded
		project: One to unfold too
	"""
	host_id = host_id or host_registry.local_host_id()
	spec = PICKER_ACTIONS[action_type]
	if spec.get("exclude_own"):
		containers = without_the_bot(host_id, containers)[0]
	projects = {}
	for container in containers:
		projects.setdefault((container.labels or {}).get("com.docker.compose.project") or None, []).append(container)
	alone = projects.pop(None, [])
	# One with a single container is that container.
	for name in [name for name, inside in projects.items() if len(inside) == 1]:
		alone += projects.pop(name)

	# As many as it lists. With none it is not offered: one with nothing left
	# but the bot was, as "(0)", and led to an empty screen.
	offered = {name: found for name in sorted(projects) if (found := offered_containers(action_type, host_id, projects[name]))}
	# The bot first, then the ones up, then the rest, by name.
	alone = sort_containers_by_priority(offered_containers(action_type, host_id, alone))
	shown = [_picker_button(action_type, host_id, container, marked_names) for container in alone]

	text = get_text(spec["prompt_key"])
	if len(alone) + sum(len(inside) + 1 for inside in offered.values()) <= FOLDED_MAX:
		for name, inside in offered.items():
			inside = [container for _shown, container in project_containers_in_order(ComposeProjectInfo(name, inside))]
			pressed = [_picker_button(action_type, host_id, container, marked_names) for container in inside]
			whole = whole_project_button(action_type, name, host_id)
			text += "\n" + folded(f"📦 {html.escape(name)} ({len(inside)})", "\n".join(filter(None, (
				buttons.rows(pressed, button_columns(), about=name), whole and buttons.row([whole], about=name)))),
				opened=name == project or any(container.name in acted or container_ref(host_id, container) in acted for container in projects[name]))
		if offered and alone:
			text += "\n" + title(f"🐳 {get_text('list_alone')}", 3)
	else:
		shown = [InlineKeyboardButton(f"📦 {name} ({len(inside)})", callback_data=f"enter{action_type}Project|{register_project_hash(name, host_id)}")
					for name, inside in offered.items()] + shown

	markup = InlineKeyboardMarkup(row_width=button_columns())
	if acted and page is None:
		# Back from one of its containers: the page it is on.
		refs = [container_ref(host_id, container) for container in alone if container.name in acted or container_ref(host_id, container) in acted]
		page = next((place for place, button in enumerate(shown) if button.callback_data.split("|", 1)[1] in refs), 0) // UPDATE_KEYBOARD_PAGE_SIZE
	page, pages = update_keyboard_page(shown, page or 0)
	start = page * UPDATE_KEYBOARD_PAGE_SIZE
	markup.add(*shown[start:start + UPDATE_KEYBOARD_PAGE_SIZE])
	if pages > 1:
		markup.row(*buttons.page_row(page, pages, lambda to: f"pickPage|{action_type}|{host_id}|{to}"))

	if action_type == "CheckUpdate" and not back_to_hosts:
		_add_check_all(markup)

	# Closing, not cancelling: a list asks nothing that could be cancelled, and
	# "Cancelar" under /info or /logs promised to undo something. Cancelling
	# is for the confirmations.
	close = InlineKeyboardButton(get_text("button_close"), callback_data="cerrar")
	# A way back to choosing the host: tapping the wrong one meant cancelling
	# and typing the command again. In the same row as the cancel button,
	# which is where the fixed buttons are expected to be.
	markup.row(*([InlineKeyboardButton(get_text("button_back"), callback_data=f"pickHosts|{action_type}")] if back_to_hosts else []), close)
	return text, markup, [*alone, *(container for inside in offered.values() for container in inside)]

def _add_check_all(markup):
	"""
	The button that checks every container of every host, on the first screen
	of /checkupdate. Not with the checks turned off, as for a whole project;
	see whole_project_button.
	"""
	if store.get("bot.check_updates"):
		markup.row(InlineKeyboardButton(get_text("button_check_all"), callback_data="pickAll|CheckUpdate"))

def _picker_button(action_type, host_id, container, marked_names=None):
	"""A container in the list of a command, or in a project of it: its state, or a check once it is done, and what tapping it does."""
	press = PICKER_ACTIONS[action_type]["container_callback"]
	if action_type == "Restart" and container.status not in STATES_UP:
		# One that is stopped is started.
		press = "run"
	# That there is an update, for the one that is about that. Not that there is
	# none, which nobody has looked at when it has never been checked.
	icon = ("⬆️" if action_type == "CheckUpdate" and update_available(container, host_id)
			else get_status_emoji(container.status, container.name, container, host_id))
	return buttons.container_button("✅" if acted_on(action_type, container, marked_names) else icon,
									container.name, f"{press}|{container_ref(host_id, container)}")

# What can be done with a project as a whole, by action: its icon, its text
# and what it sends.
WHOLE_PROJECT = {
	"Restart": ("🔄", "button_restart_project", "restartWholeProject"),
	"Run": ("▶️", "button_run_project", "runWholeProject"),
	"Stop": ("⏹️", "button_stop_project", "stopWholeProject"),
	"Delete": ("🗑️", "button_delete_project", "confirmDeleteWholeProject"),
	"CheckUpdate": ("🔄", "button_check_project", "checkUpdateWholeProject"),
	"Info": ("", "button_view_project_info", "openProject"),
}

def whole_project_button(action_type, project_name, host_id):
	"""The button for all of a project, or None where there is nothing to do with it whole."""
	# Checking a whole project ends in the list /updateall sends, and that list
	# only updates what the update cache says is pending: with the checks turned
	# off it says nothing is, so the button is not offered.
	if action_type not in WHOLE_PROJECT or (action_type == "CheckUpdate" and not store.get("bot.check_updates")):
		return None
	icon, key, press = WHOLE_PROJECT[action_type]
	return InlineKeyboardButton(f"{icon} {get_text(key)}".strip(), callback_data=f"{press}|{register_project_hash(project_name, host_id)}",
								style=buttons.RED if action_type == "Delete" else None)

# The states of a container that is up, crash-looping included.
STATES_UP = ("running", "restarting")

# Every action that offers a container picker, and the parameters it uses.
# `statuses` are the states it is offered for, all of them when it is missing.
# The only place that says so: the list as it is sent, as it is painted again
# and inside a project each had their own copy, and /exec lost the bot from its
# list on coming back from a project.
PICKER_ACTIONS = {
	"Run": {
		"container_callback": "run",
		"prompt_key": "start_a_container",
		"empty_key": "no_containers_to_start",
		"exclude_own": True,
		"statuses": ("exited", "stopped", "paused", "created"),
		"multi_action": "Run",
	},
	"Stop": {
		"container_callback": "stop",
		"prompt_key": "stop_a_container",
		"empty_key": "no_containers_to_stop",
		"exclude_own": True,
		"statuses": STATES_UP,
		"multi_action": "Stop",
	},
	"Restart": {
		"container_callback": "restart",
		"prompt_key": "restart_a_container",
		"empty_key": "no_containers_to_restart",
		"exclude_own": True,
		"multi_action": "Restart",
	},
	"Delete": {
		"container_callback": "confirmDelete",
		"prompt_key": "delete_container",
		"empty_key": "no_containers_to_delete",
		"exclude_own": True,
	},
	"Logs": {"container_callback": "logs", "prompt_key": "logs_command_container", "empty_key": "no_containers_for_logs"},
	"Logfile": {"container_callback": "logfile", "prompt_key": "show_logsfile", "empty_key": "no_containers_for_logs"},
	"Info": {"container_callback": "info", "prompt_key": "info_command_container", "empty_key": "no_containers_for_info"},
	"Compose": {"container_callback": "compose", "prompt_key": "show_compose", "empty_key": "error_no_containers_available"},
	"CheckUpdate": {
		"container_callback": "checkUpdate",
		"prompt_key": "checkupdate_command_container",
		"empty_key": "no_containers_for_checkupdate",
	},
	"ChangeTag": {
		"container_callback": "changeTagContainer",
		"prompt_key": "change_tag_container",
		"empty_key": "error_no_containers_available",
	},
	"Exec": {
		"container_callback": "askCommand",
		"prompt_key": "exec_command_container",
		"empty_key": "no_containers_for_exec",
		"statuses": STATES_UP,
	},
}


def offered_containers(action_type, host_id, containers):
	"""The ones of these an action is offered for: in a state it applies to, and not the bot where it cannot be done to it."""
	spec = PICKER_ACTIONS.get(action_type, {})
	statuses = spec.get("statuses")
	return [container for container in containers
			if (not statuses or container.status in statuses)
			and not (spec.get("exclude_own") and is_own_container(host_id, container.id, container.name))]


def acted_on(action_type, container, marked_names):
	"""
	Whether a list shows a container with a check, for having been acted on
	from it already.

	Only in /restart, where it stays in the list, and while it is up. In /stop
	and /run what worked leaves the list: whatever is still there, or back, is
	in the state it shows, and a check said "done" of one that had fallen over
	as soon as it was started.
	"""
	return bool(marked_names) and action_type.lower() == "restart" and container.name in marked_names and container.status in STATES_UP


# Which action each command opens a picker for, so a typed argument and a
# button end up in the same place.
COMMAND_PICKERS = {
	"/run": "Run", "/stop": "Stop", "/restart": "Restart", "/delete": "Delete",
	"/logs": "Logs", "/logfile": "Logfile", "/info": "Info", "/compose": "Compose",
	"/checkupdate": "CheckUpdate", "/changetag": "ChangeTag", "/exec": "Exec",
}


def find_containers_by_name(container_name, host_id=None):
	"""
	Every container with this name, as (host_entry, container).

	Names are unique within a daemon but not between them, so this can return
	more than one and the caller has to decide what that means. `host_id`
	restricts the search to one machine.

	Across hosts it goes through the same parallel sweep as the menus, with
	its deadline: asking each machine in turn left a typed "/stop plex"
	waiting on a hung host for as long as that host cared to take.
	"""
	if not host_id:
		return [(entry, container)
				for entry, _, containers in hosts_with_containers()
				for container in containers if container.name == container_name]

	matches = []
	for entry in host_registry.hosts():
		if entry["id"] != host_id:
			continue
		try:
			owner = manager(entry["id"])
			containers = owner.list_containers()
		except host_registry.HostUnavailable as e:
			debug(f"Skipping {entry.get('alias', entry['id'])} while looking for {container_name}: {e.reason}")
			continue
		except Exception as e:
			debug(f"Could not search {entry.get('alias', entry['id'])}: {e}")
			continue
		for container in containers:
			if container.name == container_name:
				matches.append((entry, container))
	return matches


def resolve_container_argument(argument):
	"""
	Turns what someone typed after a command into a container reference.

	Accepts a bare name, searched across every host, and "ganimedes:plex" to
	name the host outright. Returns (ref, name, candidates):

	  - ref and name when exactly one host has it
	  - candidates, as [(host_entry, container)], when several do
	  - all empty when nothing matches

	Searching everywhere by default is what keeps a single-host bot feeling
	unchanged while a multi-host one needs no extra typing: names rarely repeat
	between machines, and when they do the caller asks instead of guessing.
	"""
	text = (argument or "").strip()
	if not text:
		return None, None, []

	host_id = None
	if CONTAINER_REF_SEPARATOR in text:
		prefix, _, remainder = text.partition(CONTAINER_REF_SEPARATOR)
		host = host_registry.find_by_alias(prefix)
		if host is not None and remainder:
			host_id, text = host["id"], remainder.strip()

	missing = []
	if host_id:
		matches = find_containers_by_name(text, host_id)
	else:
		sections = hosts_with_containers()
		matches = [(entry, container) for entry, _, containers in sections
				for container in containers if container.name == text]
		missing = unreachable_hosts(sections)
		if not matches:
			# As a phone writes it, with a capital, or as /list shows it, by its
			# service: when it can only be one.
			alike = [(entry, container) for entry, _, containers in sections for container in containers
					if text.lower() in (container.name.lower(), str((container.labels or {}).get("com.docker.compose.service") or "").lower())]
			matches = alike if len(alike) == 1 else []
	if not matches:
		return None, text, []
	# One match is only the one meant if every host answered. With one silent,
	# a "/stop plex" meant for its plex stopped the namesake on another
	# machine without asking; now the one found has to be picked.
	if len(matches) == 1 and not missing:
		entry, container = matches[0]
		return container_ref(entry["id"], container), container.name, []
	return None, matches[0][1].name, matches


def send_container_disambiguation(action_type, container_name, candidates):
	"""
	Asks which host was meant, offering only the ones that have that name.

	The buttons are the action's ordinary container buttons, so choosing one
	goes through exactly the same path as picking it from a menu.
	"""
	spec = PICKER_ACTIONS.get(action_type)
	if spec is None or not spec.get("container_callback"):
		warning(f"No container callback for action {action_type}")
		return
	markup = InlineKeyboardMarkup(row_width=1)
	for entry, container in candidates:
		markup.add(InlineKeyboardButton(
			f'🖥️ {entry.get("alias", entry["id"])}  ·  {get_status_emoji(container.status, container.name, container, entry["id"])}',
			callback_data=f'{spec["container_callback"]}|{container_ref(entry["id"], container)}'))
	markup.add(InlineKeyboardButton(get_text("button_close"), callback_data="cerrar"))

	text = get_text("container_on_several_hosts", html.escape(container_name))
	if len(candidates) == 1:
		# Asked because a host did not answer, which may have the name too.
		text = "\n".join([get_text("container_on_one_host", html.escape(container_name), host_alias(candidates[0][0]["id"]))]
						+ [get_text("container_maybe_elsewhere", host_alias(e["id"])) for e in unreachable_hosts(hosts_with_containers())])
	sent = send_message(message=text, reply_markup=markup)
	if sent:
		# One entry per candidate, each with its own host: they come from
		# different machines, so a single host id would mislabel all but one.
		save_container_refs(sent.chat.id, sent.message_id, [
			(container_ref(entry["id"], container), container.name)
			for entry, container in candidates
		])
	return sent


PRUNE_TYPES = (
	("Containers", "button_containers"),
	("Images", "button_images"),
	("Networks", "button_networks"),
	("Volumes", "button_volumes"),
	("Builds", "button_builds"),
)


def command_title(name):
	"""The title of what a command shows, with the words of its button in /start."""
	return title(get_text(f"start_cmd_{name}"))


def host_question(action_type):
	"""
	The text of a host-selection screen: what is about to happen, and the
	question.

	Reusing an action's own prompt put its instruction in here too, so /prune
	asked for an object type and for a host in the same message, and /stop said
	"press a project or container" above a list of hosts. The instruction
	belongs on the next screen, where it is actionable.

	The titles are the short labels the /start menu already uses, so this needs
	no strings of its own.
	"""
	return f'{command_title(action_type.lower())}\n{get_text("pick_a_host")}'


def send_prune_menu():
	"""
	Opens /prune, asking which host first when there is more than one.

	The machine before the object type on purpose: this deletes things, and
	knowing where you are about to delete them is worth a tap.
	"""
	if host_registry.is_single_host():
		send_prune_types(host_registry.local_host_id())
		return

	send_message(message=host_question("prune"), reply_markup=prune_hosts_keyboard())


def prune_hosts_keyboard():
	"""One button per host, for /prune to ask which."""
	markup = InlineKeyboardMarkup(row_width=1)
	for entry in host_registry.hosts():
		markup.add(InlineKeyboardButton(
			f'🖥️ {entry.get("alias", entry["id"])}',
			callback_data=f'pruneHost|{entry["id"]}'))
	markup.add(InlineKeyboardButton(get_text("button_close"), callback_data="cerrar"))
	return markup


def render_prune_hosts(chat_id, message_id):
	"""Back from one host's object types to the choice of host."""
	edit_message_text(host_question("prune"), chat_id, message_id, reply_markup=prune_hosts_keyboard(), opens=True)


def prune_types_keyboard(host_id):
	"""
	The object-type keyboard for one host, with the way back to the choice of
	host when there was one: picking the wrong machine meant closing and
	starting /prune again.
	"""
	markup = InlineKeyboardMarkup(row_width=button_columns())
	markup.add(*[
		InlineKeyboardButton(get_text(label), callback_data=f"prune|confirmPrune{kind}|{host_id}")
		for kind, label in PRUNE_TYPES
	])
	if host_registry.is_single_host():
		markup.add(InlineKeyboardButton(get_text("button_close"), callback_data="cerrar"))
	else:
		_add_navigation(markup, "pruneHosts")
	return markup


def prune_prompt(host_id):
	"""The /prune prompt, naming the host when there is more than one."""
	if host_registry.is_single_host():
		return get_text("prune_system")
	return f'{host_label(host_id)}{get_text("prune_system")}'


def send_prune_types(host_id):
	send_message(message=prune_prompt(host_id), reply_markup=prune_types_keyboard(host_id))


def render_prune_types(chat_id, message_id, host_id):
	edit_message_text(prune_prompt(host_id), chat_id, message_id,
					reply_markup=prune_types_keyboard(host_id), opens=True)


def send_picker(action_type, host_id=None, acted=(), project=None):
	"""
	Sends the level-1 picker for one of PICKER_ACTIONS and remembers what it
	offered.

	Every reachable host is consulted. The host level only appears when more
	than one of them has something to offer: a host button leading to a single
	container is a tap that disambiguates nothing, and with one host the menu
	has to look exactly as it always did.

	Coming back from one of its containers, `host_id` is the host it is on,
	which is not asked again, and `acted` and `project` as in picker_screen.
	Raises HostUnavailable when that one does not answer: another's list in its
	place, with a container of the same name in it, was easy to take for it.

	Returns the sent message, or None when nothing was offered.
	"""
	answering = hosts_with_containers()
	if host_id and all(entry["id"] != host_id for entry, _owner, _containers in answering):
		answering.append((host_registry.host(host_id), manager(host_id), containers_on(host_id)))
	sections = _with_something_to_offer(action_type, answering)

	if not sections:
		nothing_to_show(_with_not_found(get_text(PICKER_ACTIONS[action_type]["empty_key"])), unreachable_hosts(answering))
		return None

	if len(sections) == 1:
		entry, _, containers = sections[0]
		return _send_picker_for_host(entry, containers, action_type, name_host=not host_registry.is_single_host(), acted=acted, project=project)

	back = next(((entry, containers) for entry, _, containers in sections if entry["id"] == host_id), None)
	if back:
		return _send_picker_for_host(*back, action_type, name_host=True, back_to_hosts=True, acted=acted, project=project)

	# More than one host has something: offer the hosts first.
	# No session yet: which host the menu is showing is only decided once one
	# is picked, and that is where the session is opened.
	return send_message(message=_with_not_found(host_question(action_type)),
						reply_markup=_host_picker_markup(action_type, sections))


def _with_not_found(prompt):
	"""The text of a list, saying under its title that the name typed after the command is not there."""
	name = getattr(_reply_context, "not_found", None)
	if not name:
		return prompt
	_reply_context.not_found = None
	head, _, rest = prompt.partition("\n")
	return "\n".join(filter(None, (head, get_text("container_not_found", html.escape(name)), rest)))


def _with_something_to_offer(action_type, sections):
	"""The hosts that have something to offer for a picker action, as (entry, owner, containers)."""
	return [(entry, owner, containers) for entry, owner, containers in sections
			if offered_containers(action_type, entry["id"], containers)]


def _host_picker_markup(action_type, sections):
	"""One button per host, then cancel."""
	markup = InlineKeyboardMarkup(row_width=1)
	for entry, _, containers in sections:
		markup.add(InlineKeyboardButton(
			f'🖥️ {entry.get("alias", entry["id"])}',
			callback_data=f'pickHost|{action_type}|{entry["id"]}'))
	if action_type == "CheckUpdate":
		_add_check_all(markup)
	markup.add(InlineKeyboardButton(get_text("button_close"), callback_data="cerrar"))
	return markup


def render_host_picker(chat_id, message_id, action_type):
	"""
	Repaints a host's container list as the choice of host it came from.

	Asked again rather than remembered: what each host has to offer may have
	changed since, and a host with nothing left would be a button to nowhere.
	The session the host's list opened is closed, since no host is chosen now.
	"""
	if action_type not in PICKER_ACTIONS:
		warning(f"Unknown picker action: {action_type}")
		return
	sections = _with_something_to_offer(action_type, hosts_with_containers())
	if superseded(chat_id, message_id):
		return
	clear_multi_action(chat_id, message_id)
	if not sections:
		edit_message_text(get_text(PICKER_ACTIONS[action_type]["empty_key"]), chat_id, message_id,
						reply_markup=start_dead_end_markup(chat_id, message_id), opens=True)
		return
	edit_message_text(host_question(action_type), chat_id, message_id,
					reply_markup=_host_picker_markup(action_type, sections), opens=True)


def _send_picker_for_host(entry, containers, action_type, name_host=False, back_to_hosts=False, acted=(), project=None):
	"""Sends one host's level-1 keyboard, naming the host when it is not the only one."""
	spec = PICKER_ACTIONS[action_type]
	text, markup, listed = picker_screen(containers, action_type, host_id=entry["id"], back_to_hosts=back_to_hosts, acted=acted, project=project)

	prompt = _with_not_found(text)
	if name_host:
		prompt = f'{host_label(entry["id"])}{prompt}'

	# With so many that each project has a screen of its own, back to the one
	# the container, or the project, was picked on.
	project = project or next((name for container in containers if (container.name in acted or container_ref(entry["id"], container) in acted)
								and (name := (container.labels or {}).get("com.docker.compose.project"))), None)
	apart = project and f"enter{action_type}Project|{register_project_hash(project, entry['id'])}"
	menu = (project_menu(action_type, project, host_id=entry["id"])
			if apart and any(button.callback_data == apart for row in markup.keyboard for button in row) else None)
	if menu:
		markup, prompt, listed = menu

	sent = send_message(message=prompt, reply_markup=markup)
	if sent:
		# From its first page, whatever this message showed before.
		delete_cache_item(picker_page_key(sent.chat.id, sent.message_id))
		if back_to_hosts:
			write_cache_item(host_level_key(sent.chat.id, sent.message_id), True)
		else:
			delete_cache_item(host_level_key(sent.chat.id, sent.message_id))
		save_container_cache(sent.chat.id, sent.message_id, listed, entry["id"])
	if sent and spec.get("multi_action") and store.get("bot.multi_selection"):
		save_multi_action(sent.chat.id, sent.message_id, spec["multi_action"], host_id=entry["id"])
	return sent


def host_level_key(chat_id, message_id):
	"""Cache key marking a picker that was reached by choosing a host."""
	return f"host_level_{chat_id}_{message_id}"


def render_picker_for_host(chat_id, message_id, action_type, host_id):
	"""
	Repaints a host picker as that host's container list.

	The parameters of the original action are looked up rather than carried in
	the callback: they are fixed per action, and putting them in callback_data
	would spend bytes on something already known.
	"""
	spec = PICKER_ACTIONS.get(action_type)
	if spec is None:
		warning(f"Unknown picker action: {action_type}")
		return
	try:
		owner = manager(host_id)
		containers = owner.list_containers()
	except host_registry.HostUnavailable as e:
		leave_message(message_id, chat_id)
		host_is_silent(host_id, e.reason)
		return
	except Exception as e:
		# A daemon can build a client and then fail the very next call. Left
		# uncaught this surfaced as a generic "error processing request",
		# which says nothing about the machine being unreachable.
		disconnect_host(host_id)
		leave_message(message_id, chat_id)
		host_is_silent(host_id, e)
		return

	if superseded(chat_id, message_id):
		return
	text, markup, listed = picker_screen(containers, action_type, host_id=host_id, back_to_hosts=True)
	# From its first page: the one kept was of another host's list, which this
	# one jumped to as soon as something was done in it.
	delete_cache_item(picker_page_key(chat_id, message_id))
	# Remembered on the message, so the list rebuilt after entering a project
	# or acting on a container keeps its way back. A picker that skipped the
	# choice of host, because only one had anything, has no choice to go back to.
	write_cache_item(host_level_key(chat_id, message_id), True)

	save_container_cache(chat_id, message_id, listed, host_id)
	# The session opens here, now that a host has been chosen, so every repaint
	# after a press rebuilds from that machine and not from the local one.
	if spec.get("multi_action") and store.get("bot.multi_selection"):
		save_multi_action(chat_id, message_id, spec["multi_action"], host_id=host_id)
	edit_message_text(f"{host_label(host_id)}{text}", chat_id, message_id, reply_markup=markup, opens=True)


def project_menu(action_type, project_name, marked_names=None, host_id=None):
	"""
	The Level 2 menu for a Compose project.

	Args:
		action_type: Type of action ('restart', 'run', 'stop', 'delete', 'exec', 'logs', 'logfile', 'checkupdate', 'info', 'changetag', 'compose')
		project_name: Name of the project
		marked_names: Optional set of container names already acted upon

	Returns:
		tuple: (markup, text, containers) or None if the project does not exist
	"""
	host_id = host_id or host_registry.local_host_id()
	project_info = project_on(host_id, project_name)

	if not project_info:
		return None

	# Configuration map for message keys
	message_config = {
		'delete': 'select_container_or_project_delete',
		'restart': 'select_container_or_project',
		'run': 'select_container_or_project',
		'stop': 'select_container_or_project',
	}

	# Default message key
	message_key = message_config.get(action_type.lower(), 'select_container_from_project')

	# Build Level 2 keyboard using generic function
	markup = build_compose_project_level2_keyboard(
		project_info,
		project_name,
		action_type,
		f'backTo{action_type}Level1',
		marked_names=marked_names,
		host_id=host_id
	)

	# What for, as in the list it comes from: a screen of containers does not say.
	return (markup, f'{host_label(host_id)}{command_title(action_type.lower())}\n{get_text(message_key, html.escape(str(project_name)))}',
			project_info.containers)

def build_project_level2_menu(action_type, project_name, chatId, messageId, marked_names=None, host_id=None):
	"""
	project_menu for a message already in the chat, whose record of what its
	buttons name is refreshed. As (markup, text), or None without the project.
	"""
	menu = project_menu(action_type, project_name, marked_names, host_id)
	if not menu:
		return None
	markup, text, containers = menu
	save_container_cache(chatId, messageId, containers, host_id)
	return markup, text

def handle_enter_project_level2(action_type, project_name, chatId, messageId, marked_names=None, host_id=None):
	"""
	Generic function to handle "enter...Project" callbacks (Level 2).

	Args:
		action_type: Type of action ('restart', 'run', 'stop', 'delete', 'exec', 'logs', 'logfile', 'checkupdate', 'info', 'changetag', 'compose')
		project_name: Name of the project
		chatId: Chat ID for saving cache
		messageId: Message ID for saving cache
		marked_names: Optional set of container names already acted upon

	Returns:
		None (sends message directly)
	"""
	menu = project_menu(action_type, project_name, marked_names, host_id)
	if superseded(chatId, messageId):
		return

	if not menu:
		leave_message(messageId, chatId)
		dead_end(f'{host_label(host_id or host_registry.local_host_id())}{get_text("error_project_not_found", html.escape(str(project_name)))}')
		return

	markup, text, containers = menu
	save_container_cache(chatId, messageId, containers, host_id)
	edit_message_text(text, chatId, messageId, reply_markup=markup, opens=True)

def enter_project_multi_aware(action_type, project_name, chatId, messageId, host_id=None):
	"""
	Enters a Compose project, pointing any multi-action session at it so later
	repaints land on the project list instead of the top level.
	"""
	session = load_multi_action(chatId, messageId)
	done = session["done"] if session else None
	# The session is the message's own record of its host, so it wins: what
	# the press carries is only the dispatcher's default when nothing in the
	# button names a machine.
	host_id = (session["host"] if session and session.get("host") else None) or host_id
	if session:
		save_multi_action(chatId, messageId, session["action"], 2, project_name, done, host_id)
	handle_enter_project_level2(action_type, project_name, chatId, messageId,
								marked_names=done, host_id=host_id)

def back_to_level1_multi_aware(action_type, chatId, messageId, host_id=None):
	"""Returns to the top-level list, keeping any multi-action session in sync."""
	session = load_multi_action(chatId, messageId)
	done = session["done"] if session else None
	# The session is the message's own record of its host, so it wins: what
	# the press carries is only the dispatcher's default when nothing in the
	# button names a machine.
	host_id = (session["host"] if session and session.get("host") else None) or host_id
	if session:
		save_multi_action(chatId, messageId, session["action"], 1, None, done, host_id)
	render_level1(action_type, chatId, messageId, host_id, marked_names=done)

def render_level1(action_type, chatId, messageId, host_id, marked_names=None):
	"""Back from a project to the list it is in. Pressed with the host down, it did nothing at all."""
	try:
		result = build_back_to_level1_keyboard(action_type, chatId, messageId, marked_names=marked_names, host_id=host_id, coming_back=True)
	except host_registry.HostUnavailable as e:
		leave_message(messageId, chatId)
		host_is_silent(host_id, e.reason)
		return
	if result:
		text, markup = result
		edit_message_text(f"{host_label(host_id)}{text}", chatId, messageId, reply_markup=markup, opens=True)

def close_multi_action_menu(chatId, messageId):
	"""
	Closes a multi-action menu and drops the state attached to its message.

	One opened from /start goes back to the screen it was opened from: with
	nothing left to pick, closing took the whole menu away, and the next
	command meant /start again.
	"""
	origin = start_origin(chatId, messageId)
	if origin:
		render_start_menu(chatId, messageId, origin)
		return
	delete_message(messageId, chat_id=chatId)
	clear_multi_action(chatId, messageId)
	clear_container_cache(chatId, messageId)

def refresh_multi_action_menu(chatId, messageId, container_names=None, succeeded=True, pressed=None, project=None):
	"""
	Repaints a /run, /stop or /restart menu after one of its buttons was pressed,
	so the user can keep acting on more containers without reopening it.

	The keyboard is rebuilt from the live Docker state, so this must run *after*
	the Docker action has finished. In /restart what was already acted upon is
	marked with a check; /run and /stop no longer offer it. A project list that
	runs out of services steps back to the top level, and a top level with
	nothing left closes itself, or goes back to /start when it was opened from
	there.

	Args:
		chatId: Chat ID
		messageId: ID of the menu message
		container_names: Names of the containers just acted upon, or None to
			only repaint
		succeeded: False when the action failed, so nothing is marked as done
		pressed: The session as it was when the button was pressed. The same
			message may show by now another action's list, or another host's,
			where what was done is not theirs to mark
		project: The project acted on as a whole, if one was
	"""
	# Serialised: two presses landing at once must not build their keyboards from
	# interleaved state and repaint out of order
	with _menu_refresh_lock:
		session = load_multi_action(chatId, messageId)
		if not session:
			return

		action = session["action"]
		done = session["done"]
		host_id = session["host"]

		if pressed and (pressed["action"], pressed["host"]) != (action, host_id):
			container_names = None
		if container_names and succeeded:
			done.update(container_names)
			save_multi_action(chatId, messageId, action, session["level"], session["project"], done, host_id)

		# Level 2: repaint the project, or fall through to level 1 when it is empty
		if session["level"] == 2 and session["project"]:
			menu = build_project_level2_menu(action, session["project"], chatId, messageId,
											marked_names=done, host_id=host_id)
			if menu and count_actionable_buttons(menu[0]):
				markup, text = menu
				edit_message_text(text, chatId, messageId, reply_markup=markup,
								gone=lambda: _list_left(chatId, messageId, action, host_id, 2, session["project"]))
				return
			# Reading it again takes a moment, and what it says is then done to
			# the message: not when it shows something else by now.
			if _list_left(chatId, messageId, action, host_id, 2, session["project"]):
				return
			# Nothing left here (or the project is gone): go back to the top level
			save_multi_action(chatId, messageId, action, 1, None, done, host_id)

		# Level 1: repaint, or close the menu when there is nothing left to do
		try:
			result = build_back_to_level1_keyboard(action, chatId, messageId, marked_names=done, host_id=host_id,
												# The ones from before too: working on two, each folded the other.
												acted=done.union(container_names or ()), project=project)
		except host_registry.HostUnavailable:
			result = None
		if not result or not count_actionable_buttons(buttons.plain_markup(*result)):
			if not _list_left(chatId, messageId, action, host_id, 1, None):
				close_multi_action_menu(chatId, messageId)
			return

		text, markup = result
		edit_message_text(f"{host_label(host_id)}{text}", chatId, messageId, reply_markup=markup,
						gone=lambda: _list_left(chatId, messageId, action, host_id, 1, None))

def _list_left(chat_id, message_id, action, host_id, level, project):
	"""Whether a message is no longer the list of an action, of a host or of a project of it, by what it keeps of what it is about."""
	session = load_multi_action(chat_id, message_id)
	return not session or (session["action"], session["host"], session["level"], session["project"]) != (action, host_id, level, project)

def build_back_to_level1_keyboard(action_type, chatId, messageId, marked_names=None, host_id=None, acted=(), project=None, coming_back=False):
	"""
	The list of an action, painted again: coming back from a project, or after
	acting on one of its containers.

	Args:
		action_type: One of PICKER_ACTIONS
		chatId: Chat ID for saving cache
		messageId: Message ID for saving cache
		marked_names: Optional set of container names already acted upon
		acted, project: As in picker_screen
		coming_back: Whether it takes the place of another screen, where
			something else can have been opened meanwhile

	Returns:
		tuple: (text, markup) or None if no containers
	"""
	spec = PICKER_ACTIONS.get(action_type)
	if not spec:
		return None

	host_id = host_id or host_registry.local_host_id()
	containers = containers_on(host_id)
	if coming_back and superseded(chatId, messageId):
		return None

	# None at all, or only the bot's
	if not containers or spec.get("exclude_own") and not without_the_bot(host_id, containers)[0]:
		send_message(message=f'{host_label(host_id)}{get_text(spec["empty_key"])}')
		return None

	text, markup, listed = picker_screen(
		containers,
		action_type,
		marked_names=marked_names,
		host_id=host_id,
		back_to_hosts=bool(read_cache_item(host_level_key(chatId, messageId))),
		# The page the list was on: acting on a container on page 3 does not
		# send the list back to page 1.
		page=read_cache_item(picker_page_key(chatId, messageId)) or 0,
		acted=acted,
		project=project,
	)
	save_container_cache(chatId, messageId, listed, host_id)
	return text, markup

def build_compose_project_level2_keyboard(project_info, project_name, action_type, back_callback, marked_names=None, host_id=None):
	"""
	The keyboard of a project's own screen, for a list too long to have it
	folded inside; see picker_screen.

	Args:
		project_info: Project information object
		project_name: Name of the project
		action_type: Type of action, as in PICKER_ACTIONS
		back_callback: Callback data for the back button
		marked_names: Optional set of container names already acted upon in a
			multi-action session; see acted_on

	Returns:
		InlineKeyboardMarkup: Configured keyboard
	"""
	host_id = host_id or host_registry.local_host_id()
	offered = offered_containers(action_type, host_id, project_info.containers)
	markup = InlineKeyboardMarkup(row_width=button_columns())
	markup.add(*[_picker_button(action_type, host_id, container, marked_names)
				for _shown, container in project_containers_in_order(project_info) if container in offered])
	# What acts on the project as a whole, on a row of its own.
	whole_project = whole_project_button(action_type, project_name, host_id)
	if whole_project:
		markup.row(whole_project)

	# Going back and closing, last and in one row whatever the columns: the
	# last row is where the fixed buttons are expected to be. Closing from
	# inside a project used to mean going back to the list first.
	markup.row(InlineKeyboardButton(get_text('button_back'), callback_data=back_callback),
				InlineKeyboardButton(get_text("button_close"), callback_data="cerrar"))

	return markup

def is_admin(userId):
	return str(userId) in ADMIN_IDS


# When each user who is not an administrator was last told so. Answering
# every command and button let anyone who found the bot fill the one queue the
# notifications go through, so it is said once an hour at most, and not waited
# for.
NOT_ADMIN_REPLY_EVERY = 3600
_not_admin_told = {}
_not_admin_lock = threading.Lock()

def tell_not_admin(user_id, username):
	now = time.monotonic()
	with _not_admin_lock:
		last = _not_admin_told.get(user_id)
		if last is not None and now - last < NOT_ADMIN_REPLY_EVERY:
			debug(f"User {user_id} ({username}) is not an administrator, already told")
			return
		if len(_not_admin_told) > 1000:
			for stale in [u for u, t in _not_admin_told.items() if now - t >= NOT_ADMIN_REPLY_EVERY]:
				del _not_admin_told[stale]
		_not_admin_told[user_id] = now
	warning(f"User {user_id} ({username}) tried to use admin command without permission")
	message_queue.add_message(_send_message_direct, user_id, get_text("user_not_admin"), None, "html", True, None, idempotent=False)

def update_mode(host_id, name, labels):
	"""
	What the update check does with a container, and what decided it.

	Returns (mode, label): mode is "auto", "ignore", or None to announce what
	it finds; label is the DCB-* label that decided it, or None when it was
	the setting chosen from /info or /settings.

	A label in the container wins whatever it says, `=false` included: it is
	in the compose, the bot cannot change it, and a setting overriding it
	would leave the compose saying one thing and the bot doing another.
	Ignoring wins over updating, as it always has.
	"""
	labels = labels if isinstance(labels, dict) else {}
	if LABEL_IGNORE_CHECK_UPDATES in labels or LABEL_AUTO_UPDATE in labels:
		if label_enabled(labels, LABEL_IGNORE_CHECK_UPDATES):
			return "ignore", LABEL_IGNORE_CHECK_UPDATES
		if label_enabled(labels, LABEL_AUTO_UPDATE):
			return "auto", LABEL_AUTO_UPDATE
		return None, LABEL_IGNORE_CHECK_UPDATES if LABEL_IGNORE_CHECK_UPDATES in labels else LABEL_AUTO_UPDATE
	return store.container_update_mode(host_id or host_registry.local_host_id(), name), None

def notification_level(host_id, name, labels):
	"""
	Which of a container's events the monitor announces, and what decided it.

	Returns (level, label): level is "problems", "none", or None for all of
	them; label is LABEL_NOTIFICATIONS when the label decided, or None when it
	was the setting chosen from /info or /settings. The label wins whatever it
	says, as in update_mode, and a value it does not know means all of them.

	Called on every event the monitor reads, with the labels that come inside
	the event, so it must never ask the daemon anything: a dictionary lookup
	and the settings already in memory. 2.3.0 asked for the container list and
	an inspect on each event to read a label, and on a slow server that cost
	enough CPU to take the feature away.
	"""
	if isinstance(labels, dict) and LABEL_NOTIFICATIONS in labels:
		value = str(labels[LABEL_NOTIFICATIONS]).strip().lower()
		return (value if value in NOTIFICATION_LEVELS else None), LABEL_NOTIFICATIONS
	return store.container_notification_level(host_id or host_registry.local_host_id(), name), None

def container_image(container):
	"""The image reference a container was created from, as its config says it."""
	return str(((getattr(container, "attrs", None) or {}).get("Config") or {}).get("Image") or "")

def might_be_the_bot(host_id, image):
	"""
	Whether a container could be the bot without the bot being able to tell.

	When it cannot identify itself —nothing found in /proc— an update takes
	it for any other container: stops it, and with it the update halfway
	through, which left it off. So it is not updated, nor offered to be on its
	own. Only the identification counts here, never a
	name: one that does not match is exactly how the bot fails to recognise
	itself. Going by the image is a guess, but it is only used to refuse.
	"""
	if own_container() is not None:
		return False
	if host_id != host_registry.local_host_id():
		return False
	return "docker-controller-bot" in image

def set_update_mode(host_id, name, labels, image, mode):
	"""
	Changes how the update check treats a container, from /info or /settings.

	`labels` and `image` are the container's, as last seen: whether a label
	decides instead, and whether it might be the bot.

	Returns None when it was changed, or the text that says why not: a
	DCB-* label decides it, settings.json cannot be written, or it might be
	the bot itself and the bot cannot tell.

	Going into "ignore" or out of it, what the cache knew goes. Left in, an
	update found by a /checkupdate while ignored stayed in /updateall for good,
	and one announced before ignoring it was taken, back out, for one
	already announced — and never announced again.
	"""
	if host_registry.host(host_id) is None:
		return get_text("error_invalid_selection")
	current, label = update_mode(host_id, name, labels)
	if label:
		return get_text("container_updates_by_label", label)
	if mode == "auto" and might_be_the_bot(host_id, image):
		return get_text("container_updates_maybe_the_bot")
	if not store.set_container_update_mode(host_id, name, mode):
		return get_text("container_updates_not_saved")
	if (current == "ignore") != (mode == "ignore"):
		store.forget_update_status(host_id, name)
	debug(f"Update mode of {name} on {host_registry.alias(host_id)}: {mode or 'notify'}")
	return None

def set_notification_level(host_id, name, labels, level):
	"""
	Changes which of a container's events are announced, from /info or
	/settings. None when it was changed, or the text that says why not: the
	DCB-Notifications label decides it, or settings.json cannot be written.
	"""
	if host_registry.host(host_id) is None:
		return get_text("error_invalid_selection")
	_current, label = notification_level(host_id, name, labels)
	if label:
		return get_text("container_updates_by_label", label)
	if not store.set_container_notification_level(host_id, name, level):
		return get_text("container_updates_not_saved")
	debug(f"Notifications of {name} on {host_registry.alias(host_id)}: {level or 'all'}")
	return None

# How long a container's settings are kept after it last showed up on a host
# that answered. Recreating a container is removing it and creating it again,
# and a `docker compose down` can last a weekend.
CONTAINER_SETTINGS_GRACE_DAYS = 30

def forget_gone_container_settings(sections, now=None):
	"""
	Tidies the per-container settings against what the hosts just listed.

	Two things go. What a DCB-* label now decides: the label wins, and a
	value kept underneath would come back the day the label is removed,
	months later, when nobody remembers having set it. And the settings of
	containers missing from a host that answered for
	CONTAINER_SETTINGS_GRACE_DAYS, which are said once, where notifications
	go. A host that is down or paused is not in `sections`, so nothing of
	its is touched; a removed host takes its settings with it when removed.

	`sections` is what hosts_with_containers returned. Returns the
	(host_id, name) pairs forgotten for being gone.
	"""
	if not store.container_settings() or store.settings_unreadable():
		return []
	present = {}
	for entry, _owner, containers in sections:
		host_id = entry["id"]
		present[host_id] = [container.name for container in containers]
		for container in containers:
			_mode, label = update_mode(host_id, container.name, container.labels)
			if label and store.container_update_mode(host_id, container.name):
				debug(f"{container.name} has the {label} label now: its own setting goes")
				store.set_container_update_mode(host_id, container.name, None)
			_level, label = notification_level(host_id, container.name, container.labels)
			if label and store.container_notification_level(host_id, container.name):
				debug(f"{container.name} has the {label} label now: its own setting goes")
				store.set_container_notification_level(host_id, container.name, None)
	forgotten = store.reconcile_containers(
		present, time.time() if now is None else now, CONTAINER_SETTINGS_GRACE_DAYS * 24 * 60 * 60)
	if forgotten:
		debug(f"Forgot the settings of {len(forgotten)} containers gone for {CONTAINER_SETTINGS_GRACE_DAYS} days")
		for host_id, name in forgotten:
			# Left, it would be taken up by the next container given that name,
			# as forget_container explains for a delete from the bot.
			store.forget_update_status(host_id, name)
		# In pieces: a rebuilt host can leave a list too long for one.
		for number, piece in enumerate(split_for_telegram(get_text(
				"container_settings_forgotten", CONTAINER_SETTINGS_GRACE_DAYS,
				by_host([(host_id, container_line(name)) for host_id, name in forgotten])))):
			notify_or_keep(("settings forgotten", *forgotten[0], number), piece)
	return forgotten

def update_available(container, host_id=None):
	"""
	Whether a container has a pending update, according to the cache.

	`host_id` is which host it lives on. It defaults to the local one so the
	single-host callers read as they always did, but anything iterating over
	hosts has to pass it or it would read another machine's cache entry.

	Never for a container the check ignores: a /checkupdate on it still
	finds and records what is there, and it ended up in /updateall and its
	button, with nothing that would ever take it out again.
	"""
	image_with_tag = container.attrs['Config']['Image']
	update = False
	if store.get("bot.check_updates") and update_mode(host_id, container.name, getattr(container, "labels", None))[0] != "ignore":
		try:
			if read_container_update_status(image_with_tag, container.name, host_id) is True:
				update = True
		except:
			pass
	return update

def display_containers(containers, host_id=None, names=None):
	"""
	Renders a list of containers, grouped into Compose projects and standalone.

	`host_id` is which host they came from, needed to read their update state
	from the right machine's cache. `names` is filled in with the name of each,
	by its reference: the list shows their services'.
	"""
	host_id = host_id or host_registry.local_host_id()
	# Calculate statistics
	total_containers = len(containers)

	# Cache update status and project info to avoid repeated calls
	update_cache = {}  # {container.id: bool}

	# Separate containers into projects and standalone
	project_containers = {}  # {project_name: [containers]}
	standalone_containers = []
	pending_updates = 0

	for container in containers:
		# Read labels directly for better performance
		labels = container.labels or {}
		project_name = labels.get('com.docker.compose.project')

		# Cache update status
		has_update = update_available(container, host_id)
		update_cache[container.id] = has_update
		if has_update:
			pending_updates += 1

		if project_name:
			if project_name not in project_containers:
				project_containers[project_name] = []
			project_containers[project_name].append(container)
		else:
			standalone_containers.append(container)

	# Apply rule: projects with only 1 container are shown as standalone
	single_container_projects = []
	for project_name, project_conts in list(project_containers.items()):
		if len(project_conts) == 1:
			standalone_containers.extend(project_conts)
			single_container_projects.append(project_name)

	# Remove single-container projects from project_containers
	for project_name in single_container_projects:
		del project_containers[project_name]

	# Build summary with project count
	project_count = len(project_containers)
	counts = []
	for what, how_many, action in state_counts(containers):
		said = f"{what}: {how_many}"
		counts.append(buttons.link(said, f"hostPicker|{action}|{host_id}") if how_many and offered_containers(action, host_id, containers) else said)
	if project_count > 0:
		counts.append(f"📦 {get_text('status_projects')}: {project_count}")
	updates = f"⬆️ {get_text('status_updates')}: {pending_updates}"
	counts.append(buttons.link(updates, f"hostUpdates|{host_id}") if pending_updates else updates)
	total = f"📊 {get_text('containers')}: {total_containers}"
	parts = [title(total) if host_registry.is_single_host() else f"<b>{total}</b>", "\n".join(counts)]

	def line(container, name):
		ref = container_ref(host_id, container)
		if names is not None:
			names[ref] = container.name
		return (f"{get_status_emoji(container.status, container.name, container, host_id)} {buttons.link(name, f'open|{ref}')}"
				+ (" ⬆️" if update_cache[container.id] else ""))

	# Separate bot container from other standalone containers
	bot_container = None
	other_standalone = []
	if standalone_containers:
		for container in standalone_containers:
			if is_own_container(host_id, container.id, container.name):
				bot_container = container
			else:
				other_standalone.append(container)

	# The bot first, then the projects, and the ones on their own last. Each
	# project under its name; without any, there is nothing to tell apart.
	alone = ([line(bot_container, bot_container.name)] if bot_container else [])
	for project_name in sorted(project_containers.keys()):
		opens = f"openProject|{register_project_hash(project_name, host_id)}"
		parts.append(title(f"📦 {buttons.link(project_name, opens)}", 3) + "\n" + bullets(
			line(container, shown) for shown, container in project_containers_in_order(ComposeProjectInfo(project_name, project_containers[project_name]))))
	alone += [line(container, container.name) for container in sort_containers_by_priority(other_standalone)]
	if alone:
		parts.append((title(f"🐳 {get_text('list_alone')}", 3) + "\n" if project_containers else "") + bullets(alone))
	return "\n".join(parts)

def send_project_info(host_id, project_name, trail=()):
	"""
	What is known of a project. With a Back, to where its name was tapped or to
	the list it was picked from: with only a way to close, the next one meant
	/info all over again.
	"""
	project_info = project_on(host_id, project_name)
	sent = send_message(message=manager(host_id).get_project_info_formatted(project_name, project_info),
						reply_markup=_add_navigation(InlineKeyboardMarkup(row_width=1), "infoBack"))
	if sent and project_info:
		save_container_cache(sent.chat.id, sent.message_id, project_info.containers, host_id)
	if sent:
		note_trail(sent, [*trail, ["project", host_id, project_name]])

def send_list():
	"""
	/list. Twelve hosts' worth of containers do not fit one message: the close
	button goes on the last piece, and takes the others with it.
	"""
	names = {}
	sent = send_split_message(display_all_hosts(comando="/list", names=names), reply_markup=create_simple_keyboard("button_close"))
	if sent:
		note_trail(sent, [["list"]])
		for message_id in (sent.message_id, *companions(sent.chat.id, sent.message_id)):
			save_container_refs(sent.chat.id, message_id, names.items())

def pending_updates(sections=None):
	"""
	Every container with an update waiting, across the fleet, as [reference,
	name] pairs: host by host, each one sorted the way its lists are. Or only
	among `sections`, as hosts_with_containers gives them.

	One list for /updateall and for its button, which had a copy each.
	"""
	pending = []
	for entry, _owner, containers in hosts_with_containers() if sections is None else sections:
		# Sorted within each host: bot first, then running, then stopped (all
		# alphabetically). Sorting the fleet as one list would interleave
		# machines, and the host is the coarser grouping. Parallel listing,
		# so a hung host degrades this instead of holding it for its timeout.
		for container in sort_containers_by_priority(containers, entry["id"]):
			if update_available(container, entry["id"]):
				pending.append([container_ref(entry["id"], container), container.name])
	return pending

def sort_containers_by_priority(containers, host_id=None):
	"""
	Sort containers with consistent priority:
	1. The bot's own container first
	2. Running/restarting containers (alphabetically)
	3. Stopped/paused/exited containers (alphabetically)

	Args:
		containers: List of container objects

	Returns:
		List of sorted containers
	"""
	def sort_key(container):
		# Priority 1: Bot container first
		is_bot = 0 if is_own_container(host_id, container.id, container.name) else 1

		# Priority 2: Running containers before stopped
		is_running = 0 if container.status in ['running', 'restarting'] else 1

		# Priority 3: Alphabetical by name
		name_lower = container.name.lower()

		return (is_bot, is_running, name_lower)

	return sorted(containers, key=sort_key)

def project_containers_in_order(project_info):
	"""
	A project's containers as its screens list them, as (name, container): the
	ones up first, and by name.

	The name is its service's, and the container's own where a service has
	several: taken service by service, of three replicas only one was there,
	and stopping it left no way to reach the others. A container the project
	has without a service (Nextcloud AIO spawns some, with the project's label
	alone) goes by its own too.
	"""
	service = {container.id: (container.labels or {}).get('com.docker.compose.service') or container.name for container in project_info.containers}
	replicas = list(service.values())
	ordered = sorted(project_info.containers, key=lambda c: (c.status not in STATES_UP, service[c.id].lower(), c.name.lower()))
	return [(service[c.id] if replicas.count(service[c.id]) == 1 else c.name, c) for c in ordered]

def get_container_health_status(container):
	"""Get the health status of a container. Returns 'healthy', 'unhealthy', 'starting', or None"""
	try:
		state = container.attrs.get('State', {})
		health = state.get('Health', {})
		if health:
			return health.get('Status')  # 'healthy', 'unhealthy', 'starting'
	except:
		pass
	return None

def get_health_status_text(container):
	"""Get formatted health status text with emoji for display"""
	health = get_container_health_status(container)
	if health == "healthy":
		return f"💚 {get_text('health_healthy')}"
	elif health == "unhealthy":
		return f"🟢 (💔) {get_text('health_unhealthy')}"
	elif health == "starting":
		return f"🟡 {get_text('health_starting')}"
	return None

def get_status_emoji(statusStr, containerName, container=None, host_id=None):
	status = "🟢"
	if statusStr == "exited" or statusStr == "dead":
		status = "🔴"
	elif statusStr == "restarting" or statusStr == "removing":
		status = "🟡"
	elif statusStr == "paused":
		status = "🟠"
	elif statusStr == "created":
		status = "🔵"
	elif statusStr == "running" and container:
		# Check health status if container is running
		health = get_container_health_status(container)
		if health == "healthy":
			status = "💚"  # Healthy running container
		elif health == "unhealthy":
			status = "🟢 (💔)"  # Unhealthy running container
		elif health == "starting":
			status = "🟡"  # Health check in progress

	if is_own_container(host_id, getattr(container, "id", None), containerName):
		status = "👑"
	return status

def get_random_available_port(host_id=None):
	"""
	A free port on one host, or None when none was found.

	Same rule as check_specific_port: a port free on the bot's machine says
	nothing about the machine the user is looking at, so handing that number
	back would be a wrong answer rather than a rough one. Raises
	HostUnavailable when that host cannot say, which is not having none free.
	"""
	host_id = host_id or host_registry.local_host_id()
	owner = manager(host_id)
	try:
		return port_manager.get_random_available_port(manager=owner)
	except Exception as e:
		warning(f"Could not generate a port on {host_id}: {e}")
		raise host_registry.HostUnavailable(host_id, e)

def _port_sort_key(published):
	"""Sorts ("8000-8010", "80/tcp") by 8000, and anything unreadable last."""
	port, inside = published
	try:
		first = int(str(port).split("-", 1)[0])
	except ValueError:
		first = 65536
	return first, str(inside).partition("/")[2], str(port), str(inside)


def show_container_ports(host_id=None):
	"""
	Show all ports used by containers on one host.

	Per host rather than merged: a port is only in use or free on a given
	machine, and a single list would suggest a conflict where there is none.
	"""
	host_id = host_id or host_registry.local_host_id()
	try:
		# Inspected, not just listed: the bindings come from
		# HostConfig.PortBindings, which only the inspect carries, and a
		# stopped container's ports are nowhere else.
		containers = manager(host_id).list_containers(inspect=True)
	except host_registry.HostUnavailable as e:
		host_is_silent(host_id, e.reason)
		return
	except Exception as e:
		warning(f"Could not list ports on {host_alias(host_id)}: {e}")
		disconnect_host(host_id)
		host_is_silent(host_id, e)
		return

	# Sort containers: bot first, then running, then stopped (all alphabetically)
	sorted_containers = sort_containers_by_priority(containers)

	rows = []

	for container in sorted_containers:
		try:
			ports, is_host_network = port_manager.get_container_ports(container)
			running = container.status in ['running', 'restarting']
			name = f"{'🟢' if running else '🔴'} {buttons.link(container.name, f'open|{container_ref(host_id, container)}')}"
			if is_host_network:
				# Host network shares the host's network namespace: we don't
				# list ports here, just indicate the container uses host mode.
				if running:
					rows.append(("host", name, ""))
				continue
			# Remove duplicates and sort, by the first port of each: a range
			# such as 8000-8010 made int() raise, and the container was left
			# out of the list altogether.
			for port, inside in sorted(set(ports), key=_port_sort_key):
				rows.append((f"<b>{html.escape(str(port))}</b>", name, html.escape(str(inside))))
		except Exception as e:
			debug(f"Error getting ports from container {container.name}: {e}")
			continue

	# Add inline keyboard with Generate, Check and Close buttons
	markup = InlineKeyboardMarkup(row_width=2)
	# Con su host: generar y comprobar son preguntas sobre una máquina, y sin
	# él contestaban siempre por la local aunque estuvieras viendo otra.
	markup.add(
		InlineKeyboardButton(get_text("ports_button_generate"), callback_data=f"generatePort|{host_id}"),
		InlineKeyboardButton(get_text("ports_button_check"), callback_data=f"checkPort|{host_id}")
	)
	# With the way back to the choice of host when there was one, as /prune.
	if host_registry.is_single_host():
		markup.add(InlineKeyboardButton(get_text("button_close"), callback_data="cerrar"))
	else:
		_add_navigation(markup, "portsHosts")

	if not rows:
		send_message(message=get_text("ports_no_containers"), reply_markup=markup)
		return

	sent = send_split_message(f'{host_label(host_id)}{get_text("ports_list_header")}\n'
						+ table(rows, (get_text("table_port"), get_text("table_container"), get_text("table_inside"))), reply_markup=markup)
	if sent:
		note_trail(sent, [["ports", host_id]])
		for message_id in (sent.message_id, *companions(sent.chat.id, sent.message_id)):
			save_container_cache(sent.chat.id, message_id, containers, host_id)

def ask_port_to_check(userId, host_id=None, wrong=""):
	"""
	Asks for a port number, remembering which host the answer is about.

	The host is carried in the state rather than looked up when the number
	arrives: by then the screen it came from is gone, and defaulting to the
	local machine is how this used to answer about the wrong one. `wrong` is
	what was wrong with the last answer.
	"""
	host_id = host_id or host_registry.local_host_id()
	debug(f"Running command: ask_port_to_check for user {userId} on {host_id}")
	# Back to the ports of the host, looked up again: the list may have been
	# several messages.
	markup = question_keyboard(back_callback=f"portsHost|{host_id}")
	question = "\n".join(filter(None, (typed_prompt("ports_ask_port"), wrong)))
	x = send_message(message=f'{host_label(host_id)}{question}', reply_markup=markup)
	if x:
		save_port_check_request_state(userId, x.message_id, host_id)

def send_ports_menu():
	"""
	Opens /ports, asking which host first when there is more than one.

	A port being taken is a property of one machine, so the answer only means
	anything once a host is chosen.
	"""
	if host_registry.is_single_host():
		show_container_ports(host_registry.local_host_id())
		return

	markup = InlineKeyboardMarkup(row_width=1)
	for entry in host_registry.hosts():
		markup.add(InlineKeyboardButton(
			f'🖥️ {entry.get("alias", entry["id"])}',
			callback_data=f'portsHost|{entry["id"]}'))
	markup.add(InlineKeyboardButton(get_text("button_close"), callback_data="cerrar"))
	send_message(message=host_question("ports"), reply_markup=markup)


def check_specific_port(port_number, host_id=None):
	"""
	Whether a port is free on one host, as (is_available, message, the
	container that has it as [(reference, name)], empty when none does).

	The host is not optional in meaning, only in signature: a port is taken or
	free on a single machine. Answering about the local one while the user is
	looking at another is a wrong answer, not an approximation.
	"""
	host_id = host_id or host_registry.local_host_id()
	try:
		owner = manager(host_id)
	except host_registry.HostUnavailable as e:
		return False, host_unusable(host_id, e.reason), []
	try:
		is_available, message_key, container = port_manager.check_port_availability(
			port_number, manager=owner)
	except Exception as e:
		warning(f"Could not check port {port_number} on {host_id}: {e}")
		return False, host_unusable(host_id, e), []

	if container is not None:
		ref = container_ref(host_id, container)
		return is_available, get_text(message_key, port_number, named(ref, container.name)), [(ref, container.name)]
	return is_available, get_text(message_key, port_number), []

def print_donors():
	donors = get_array_donors_online()
	if donors:
		send_message(message=get_text("donors_list", bullets(html.escape(str(donor)) for donor in donors)),
					reply_markup=create_simple_keyboard("button_close"))
	else:
		dead_end(get_text("error_getting_donors"))

def get_array_donors_online():
	headers = {
		'Cache-Control': 'no-cache',
		'Pragma': 'no-cache'
	}

	# With a deadline and its failures caught, like every other request the
	# bot makes: a server that accepted the connection and never answered
	# held the worker for good, and a network error reached nobody.
	try:
		response = requests.get(DONORS_URL, headers=headers, timeout=10)
	except requests.RequestException as e:
		error(f"Error getting donors: {e}")
		return []
	if response.status_code == 200:
		try:
			data = response.json()
			if isinstance(data, list):
				return sorted(data, key=str)
			else:
				error(f"Error getting donors: data is not a list [{str(data)}]")
				return []
		except ValueError:
			error(f"Error getting donors: data is not a json [{response.text}]")
			return []
	else:
		error(f"Error getting donors: error code [{response.status_code}]")
		return []

# --- REFERENCIAS DE CONTENEDOR -------------------------------------------
#
# A container is identified by which host it is on plus its short id, because
# five hex characters are only unique within one daemon. The two travel
# together through callback_data and the message caches as
#
#     <hostId>:<shortId>        e.g. h_5f55:9a3b1
#
# so that a button carries everything needed to act on the right machine. That
# is what keeps every operation from having to grow a host argument of its
# own: whatever holds a reference can find its way back to the host.
CONTAINER_REF_SEPARATOR = ":"


def make_ref(host_id, container_id):
	"""Builds the reference for a container on a host."""
	return f"{host_id}{CONTAINER_REF_SEPARATOR}{container_id[:CONTAINER_ID_LENGTH]}"


def container_ref(host_id, container):
	"""The reference for a container object on a host."""
	return make_ref(host_id, container.id)


def parse_ref(ref):
	"""
	Splits a reference into (host_id, short_id).

	A bare short id means the local host. That is what a button sent before the
	upgrade carries, and pressing one of those has to keep working rather than
	failing with something inscrutable.
	"""
	text = str(ref or "")
	if CONTAINER_REF_SEPARATOR in text:
		host_id, _, short_id = text.partition(CONTAINER_REF_SEPARATOR)
		return host_id, short_id
	return host_registry.local_host_id(), text


def ref_host(ref):
	"""The host a reference points at."""
	return parse_ref(ref)[0]


def ref_id(ref):
	"""The short container id a reference points at."""
	return parse_ref(ref)[1]


def manager_for(ref):
	"""
	The manager for the host a reference points at.

	Raises host_registry.HostUnavailable when that host cannot be reached, so
	a caller acting on one container gets the same treatment as one sweeping
	all of them.
	"""
	return manager(ref_host(ref))


def find_container(ref):
	"""
	(manager, container) for a reference, or (None, None) when it cannot be
	found — an unreachable host, or a container that is gone.
	"""
	try:
		owner = manager_for(ref)
	except host_registry.HostUnavailable as e:
		debug(f"Cannot reach the host for {ref}: {e.reason}")
		return None, None
	try:
		return owner, owner.client.containers.get(ref_id(ref))
	except Exception as e:
		debug(f"Container {ref} not found: {e}")
		return None, None


def find_live_container(ref, name):
	"""
	find_container, for a reference that may be older than the container.

	Updated from outside the bot, a container comes back with another ID and
	the same name. A list of updates can be days old, so what it holds is
	looked up by name — on its own host only, as the buttons are.

	What the reference finds counts only if it still has that name. It
	carries five characters of the ID, which a container created since can
	share: with the listed one recreated, that one was the only match, and
	confirming the list updated it instead. Two containers on a host cannot
	share a name, so one that has it is the one the name finds anyway.
	"""
	owner, container = find_container(ref)
	if container is None or container.name != name:
		current_id = find_container_id_on_host(ref_host(ref), name)
		owner, container = find_container(make_ref(ref_host(ref), current_id)) if current_id else (None, None)
	if container is None or container.name != name:
		return None, None
	return owner, container


def runs_latest_image(ref, name):
	"""
	Whether a container already runs the newest image its tag has here.

	The pending-update cache is only rewritten by the next check, hours away.
	A container updated from outside the bot in between still read as
	pending, and updating it pulled nothing new and recreated it for nothing.
	The check pulls the image when it finds an update, so locally the tag
	already points at it: a container running that image is up to date, and
	the cache is told so.
	"""
	owner, container = find_live_container(ref, name)
	if container is None:
		return False
	try:
		image_with_tag = container.attrs['Config']['Image']
		local_id = container.image.id
		latest = owner.client.images.get(image_with_tag)
		if local_id != latest.id and not same_running_manifest(owner.client, container, local_id, latest):
			return False
	except Exception as e:
		debug(f"Could not compare the image of {name}: {e}")
		return False
	save_container_update_status(image_with_tag, container.name, False, owner.host_id)
	return True


def project_on(host_id, project_name):
	"""
	A host's project, or None when it has none by that name.

	Raises HostUnavailable when the host cannot say. A host has two ways of
	failing at that: not giving a client at all, and giving one that fails on
	the very next call —which is what a Docker mid-restart does—. Both mean the
	same thing, and neither that the project does not exist, as was said.
	"""
	owner = manager(host_id)
	try:
		return owner.get_project_info(project_name)
	except Exception as e:
		warning(f"Could not read project {project_name} on {host_alias(host_id)}: {e}")
		disconnect_host(host_id)
		raise host_registry.HostUnavailable(host_id, e)


# Telegram refuses a message over 4096 characters, counted after the markup is
# parsed. The raw text is held well under that, tags included.
MESSAGE_SPLIT_BUDGET = 3500

# The tags split_for_telegram keeps balanced across a cut, outermost first.
SPLIT_KEPT_TAGS = ("ul", "table", "pre", "b", "i", "code")


def split_for_telegram(text, budget=MESSAGE_SPLIT_BUDGET):
	"""
	Splits an HTML message into pieces Telegram will take, in order.

	Cuts fall on a blank line where there is one, so a group is not torn
	across two messages: first one outside a <pre> — between hosts —, then
	before a title — between Compose projects —, then on a blank line inside a
	<pre>, and on any line otherwise. Never on
	the blank line just before a <pre> opens, which would leave a host's
	heading and counts in one message and its containers in the next.

	A tag cut in two — the <pre> of a listing, the <b> around a list of names —
	is closed at the end of one piece and opened again at the start of the
	next, or the second half would lose its format and the first be refused
	for an unclosed tag.

	A text that fits comes back whole, so a short message is unchanged. What
	the buttons in it send does not count: nobody reads it, and it is not in
	the message where Telegram's limit is that one.
	"""
	if buttons.length(text) <= budget:
		return [text]

	pieces = []
	carried = dict.fromkeys(SPLIT_KEPT_TAGS, 0)
	current = []

	def emit(lines):
		while lines and not lines[-1].strip():
			lines = lines[:-1]
		if not lines:
			return
		body = "\n".join(lines)
		reopen = "".join(f"<{tag}>" * carried[tag] for tag in SPLIT_KEPT_TAGS)
		for tag in SPLIT_KEPT_TAGS:
			carried[tag] = max(0, carried[tag] + body.count(f"<{tag}>") - body.count(f"</{tag}>"))
		close = "".join(f"</{tag}>" * carried[tag] for tag in reversed(SPLIT_KEPT_TAGS))
		# A list opened on the last line of a piece has nothing in it there.
		pieces.append(re.sub(r"<(ul|table)>\s*</\1>", "", reopen + body + close))

	# Room kept for the tags reopened at the start and closed at the end.
	room = budget - 100
	for line in text.split("\n"):
		# A line that only closes tags stays with what it closes, in the
		# room kept above. Cut before it, a listing's final "</pre>" became a
		# last piece with no text in it, which Telegram refuses, and that
		# last piece is the one carrying the keyboard.
		if current and re.fullmatch(r"(?:</\w+>)+", line.strip()):
			current.append(line)
			continue
		# A loop, not an if: what is left after cutting at a blank line can
		# still be too long with this line on it.
		while current and buttons.length("\n".join(current + [line])) > room:
			cut = _split_point(current, line, carried["pre"] > 0)
			emit(current[:cut])
			current = current[cut:]
			while current and not current[0].strip():
				current = current[1:]
		current.append(line)
	emit(current)
	return pieces


def _split_point(lines, following, in_pre):
	"""
	Where split_for_telegram cuts `lines`: the index of the blank line, or the
	title, it starts the next piece at, or len(lines) to cut after all of them.
	`following` is the line about to be added, and `in_pre` whether the first
	of `lines` is inside a <pre>.
	"""
	outside, inside = [], []
	titles = [index for index, line in enumerate(lines + [following]) if index > 0 and line.startswith("<h")]
	depth = 1 if in_pre else 0
	for index, existing in enumerate(lines):
		after = lines[index + 1] if index + 1 < len(lines) else following
		if index > 0 and not existing.strip() and not after.lstrip().startswith("<pre>"):
			(inside if depth > 0 else outside).append(index)
		depth += existing.count("<pre>") - existing.count("</pre>")
	candidates = outside or titles or inside
	return candidates[-1] if candidates else len(lines)


def send_split_message(text, reply_markup=None):
	"""
	Sends `text` in as many messages as it takes, the keyboard on the last.

	Each piece knows the others, so that a button on any of them —close,
	cancel, confirm, or one of the ones in the text— takes the whole of it away
	and not only the piece it is on. Returns the last message sent.
	"""
	pieces = split_for_telegram(text)
	if len(pieces) > 1:
		_give_up_start_menu_message(reply_markup)
	every = []
	sent = None
	for index, piece in enumerate(pieces):
		sent = send_message(message=piece, reply_markup=reply_markup if index == len(pieces) - 1 else None)
		if sent:
			every.append(sent.message_id)
	if sent and len(every) > 1:
		for message_id in every:
			write_cache_item(_companions_key(sent.chat.id, message_id), [other for other in every if other != message_id])
	return sent


def edit_split_message(text, chat_id, message_id, reply_markup=None):
	"""
	Paints again, each on its own, the pieces of what send_split_message sent.
	False, with nothing done, when it takes more of them now, or fewer.
	"""
	every = sorted([message_id, *companions(chat_id, message_id)])
	pieces = split_for_telegram(text)
	if len(pieces) != len(every):
		return False
	for piece, painted in zip(pieces, every):
		edit_message_text(piece, chat_id, painted, reply_markup=reply_markup if painted == every[-1] else None)
	return True


def _companions_key(chat_id, message_id):
	return f"companions_{chat_id}_{message_id}"


def companions(chat_id, message_id):
	"""The other pieces of a message send_split_message sent in several: none for a whole one."""
	return read_cache_item(_companions_key(chat_id, message_id)) or []


def delete_companions(chat_id, message_id):
	"""Deletes the other pieces of a message sent in several, and says whether there were any."""
	others = companions(chat_id, message_id)
	delete_cache_item(_companions_key(chat_id, message_id))
	for companion in others:
		delete_cache_item(_companions_key(chat_id, companion))
		delete_message(companion, chat_id)
	return bool(others)


def display_all_hosts(comando="", names=None):
	"""
	The container listing for every host, one section each. `names` as in
	display_containers.

	Rendering per host and stitching the sections together, rather than
	threading a host through the renderer, keeps the single-host output
	byte-identical to what it has always been.
	"""
	if host_registry.is_single_host():
		host_id = host_registry.local_host_id()
		try:
			containers = manager(host_id).list_containers(comando=comando)
		except host_registry.HostUnavailable as e:
			return host_unusable(host_id, e.reason, "list_host_unreachable")
		except Exception as e:
			# A daemon can build a client and then fail the very next call —
			# a Docker that is restarting does exactly that. Catching only
			# HostUnavailable left /list raising on the commonest setup there
			# is: a single host, mid-restart.
			warning(f"Could not list containers on {host_alias(host_id)}: {e}")
			disconnect_host(host_id)
			return host_unusable(host_id, e, "list_host_unreachable")
		return display_containers(containers, host_id, names)

	sections = hosts_with_containers(comando)
	rendered = []
	for entry, _, containers in sections:
		body = display_containers(containers, entry["id"], names) if containers else get_text("list_host_empty")
		rendered.append(title(f"🖥️ {host_alias(entry['id'])}") + f"\n{body}")

	for entry in unreachable_hosts(sections):
		rendered.append(get_text("list_host_unreachable", host_alias(entry["id"]), ""))

	return "\n\n".join(rendered) if rendered else get_text("error_no_containers_available")


# The listing threads in flight, one per host and filter at most, with when
# each was started; and the last answer each gave, stamped with when. Module-
# level because the point of them is what another call started or left behind:
# see hosts_with_containers.
_listings = {}
_listing_results = {}
_listings_lock = threading.Lock()


def hosts_with_containers(comando="",
						snapshot_deadline_seconds=host_registry.PROBE_TIMEOUT_SECONDS,
						list_deadline_seconds=20):
	"""
	Every reachable host and its containers, in the order the hosts are
	configured.

	Returns [(host_entry, manager, containers)]. Hosts that do not answer are
	left out: one machine being down has to degrade what it can and nothing
	else.

	Reachability is pre-filtered with the parallel snapshot, and the listings
	then run one thread per host under a single deadline. Listing one host
	after another meant a hung machine held every menu for its own timeout
	before the next host was even tried, so with one machine unplugged the
	whole bot looked frozen.

	The deadline for the listings is shorter than the working client's own
	timeout on purpose: a menu that waits the full 30s has already failed the
	person looking at it. Waiting for the probe is bounded by the probe's
	timeout, which is what its deadline is taken from.

	A listing another sweep started moments ago is shared rather than repeated.
	One still running from longer ago than the deadline is not asked again: it
	is not answering anyway, and starting a second one would leave a thread
	behind on every refresh of a menu. It counts as down for this sweep, and
	giving up on it closes its client, which is what lets the thread that was
	left behind come back.
	"""
	configured = host_registry.hosts()
	if not configured:
		return []
	statuses = host_registry.status_snapshot(
		deadline_seconds=snapshot_deadline_seconds, entries=configured)

	def list_one(entry, key):
		host_id = entry["id"]
		try:
			owner = manager(host_id)
			outcome = (entry, owner, owner.list_containers(comando=comando))
		except host_registry.HostUnavailable as e:
			debug(f"Skipping host {entry.get('alias', host_id)}: {e.reason}")
			outcome = e
		except Exception as e:
			warning(f"Could not list containers on {entry.get('alias', host_id)}: {e}")
			outcome = e
		with _listings_lock:
			# Stamped with when it finished, so every sweep sharing this
			# listing can tell an answer given during it from a stale one.
			_listing_results[key] = (time.monotonic(), outcome)
			# Only if it is still this thread: a later sweep may have given
			# up on this one and started its own.
			if _listings.get(key, (None,))[0] is threading.current_thread():
				_listings.pop(key, None)

	started = time.monotonic()
	asked = []
	for entry in configured:
		host_id = entry["id"]
		if not statuses.get(host_id, (False, ""))[0]:
			continue
		# Per host and per filter: a /run menu and a /stop menu open at once
		# want different lists, and neither can stand in for the other.
		key = (host_id, comando)
		with _listings_lock:
			previous, since = _listings.get(key, (None, 0))
			if previous is not None and previous.is_alive():
				if started - since > list_deadline_seconds:
					debug(f"Host {entry.get('alias', host_id)} is still listing from an earlier sweep: leaving it out")
					continue
				# A sweep running alongside this one —two menus, or the update
				# pass and the start-up message— asked a moment ago. Sharing
				# its answer, rather than leaving the host out, is what keeps a
				# healthy machine from being reported down.
				asked.append((entry, key, previous))
				continue
			thread = threading.Thread(target=list_one, args=(entry, key), daemon=True)
			_listings[key] = (thread, started)
		thread.start()
		asked.append((entry, key, thread))

	deadline = started + list_deadline_seconds
	for _, _, thread in asked:
		thread.join(max(0, deadline - time.monotonic()))

	sections = []
	for entry, key, _ in asked:
		with _listings_lock:
			stamped = _listing_results.get(key)
		outcome = stamped[1] if stamped and stamped[0] >= started else None
		if isinstance(outcome, tuple):
			sections.append(outcome)
		else:
			# It raised, or it is still going past the deadline: a blocking
			# socket read cannot be cancelled, so it is left behind and the
			# host counts as down for this sweep rather than holding the menu.
			disconnect_host(entry["id"])
	return sections


def unreachable_hosts(sections):
	"""
	The configured hosts missing from `sections`, so the interface can say so
	instead of quietly showing less than the user has.
	"""
	present = {entry["id"] for entry, _, _ in sections}
	return [entry for entry in host_registry.hosts() if entry["id"] not in present]


def get_container_id_by_name(container_name, debugging=False):
	"""
	The short id of a container by name, on the local host.

	Deliberately local-only, and only used for the bot's own container and its
	updater, which exist on exactly one machine. Anything that could be on
	another host goes through find_container_id_on_host or
	resolve_container_argument instead.
	"""
	if debugging:
		debug(f"Finding container {container_name}")
	containers = local_manager().list_containers()
	for container in containers:
		if container.name == container_name:
			if debugging:
				debug(f"Container {container_name} found")
			return container.id[:CONTAINER_ID_LENGTH]
	if debugging:
		debug(f"Container {container_name} not found")
	return None

def sanitize_text_for_filename(text):
	sanitized = re.sub(r'[^a-zA-Z0-9._-]', '_', text)
	sanitized = re.sub(r'_+', '_', sanitized)
	return sanitized

def _cache_dir():
	directory = os.path.join(store.state_dir(), "cache")
	os.makedirs(directory, exist_ok=True)
	return directory

def _cache_path(key):
	"""
	Location of one entry of the session cache.

	This cache holds short-lived interface state: which containers an open menu
	is offering, what a user is being asked to type, the mapping from the
	hashes in callback_data back to project names. It lives under the storage
	volume rather than in the container filesystem so that buttons on messages
	sent before an update still work afterwards.

	The key becomes a file name, so it is sanitised: every key is built by the
	bot today, but one that ever carried a slash would write outside the cache.
	"""
	return os.path.join(_cache_dir(), f"{sanitize_text_for_filename(str(key))}.json")

# An entry not read for this long is gone: this is interface state for menus
# nobody is looking at any more, and it sits in the storage volume, which is
# the one directory that survives every update.
CACHE_TTL_SECONDS = 7 * 24 * 60 * 60

# Sets do not survive a round trip through JSON, and two of the entries here
# hold one (which containers are selected, which are already done). Tagged on
# the way out and rebuilt on the way in, so callers keep working with sets.
_SET_TAG = "__set__"

def _encode_cache_value(value):
	if isinstance(value, (set, frozenset)):
		return {_SET_TAG: sorted(value, key=str)}
	raise TypeError(f"{type(value).__name__} is not cacheable")

def _decode_cache_value(document):
	if len(document) == 1 and _SET_TAG in document:
		return set(document[_SET_TAG])
	return document

def write_cache_item(key, value):
	"""
	Stores one entry of the session cache, as JSON.

	JSON and not pickle: this directory is in the storage volume the user
	mounts, and unpickling is running whatever is in the file. Nothing in here
	needs more than what JSON carries.
	"""
	with _cache_lock:
		path = _cache_path(key)
		temporary = f"{path}.tmp"
		try:
			with open(temporary, "w", encoding="utf-8") as handle:
				json.dump(value, handle, default=_encode_cache_value, ensure_ascii=False)
			os.replace(temporary, path)
		except Exception as e:
			error(f"Error writing cache item: {key} - {e}")
			try:
				os.remove(temporary)
			except OSError:
				pass

def read_cache_item(key):
	"""
	One entry of the session cache, or None when it is missing or expired.

	Reading pushes the expiry back: an entry is dropped after a week of nobody
	touching it, not a week after it was written, so a menu still in use does
	not stop working underneath someone.
	"""
	with _cache_lock:
		path = _cache_path(key)
		try:
			if time.time() - os.path.getmtime(path) > CACHE_TTL_SECONDS:
				os.remove(path)
				return None
			with open(path, "r", encoding="utf-8") as handle:
				value = json.load(handle, object_hook=_decode_cache_value)
			os.utime(path, None)
			return value
		except (OSError, ValueError):
			return None

def delete_cache_item(key):
	"""Delete cache item with thread-safe lock to prevent corruption."""
	with _cache_lock:
		try:
			os.remove(_cache_path(key))
		except OSError as e:
			if not isinstance(e, FileNotFoundError):
				debug(f"Could not delete cache item {key}: {e}")

def sweep_cache():
	"""
	Drops expired entries, and anything left by a version that wrote pickles.

	Without this the directory only ever grows: every menu, every prompt and
	every update selection leaves a file behind in a volume nobody looks at.
	Returns how many files were removed, which is what the test asserts on.
	"""
	removed = 0
	with _cache_lock:
		try:
			names = os.listdir(_cache_dir())
		except OSError as e:
			debug(f"Could not sweep the cache: {e}")
			return 0
		for name in names:
			path = os.path.join(_cache_dir(), name)
			try:
				# Anything that is not a .json is either a half-written
				# temporary or a pickle from before this format, and neither is
				# ever read again.
				if not name.endswith(".json") or time.time() - os.path.getmtime(path) > CACHE_TTL_SECONDS:
					os.remove(path)
					removed += 1
			except OSError as e:
				debug(f"Could not remove cache file {name}: {e}")
	if removed:
		debug(f"Session cache: removed {removed} stale entries")
	return removed

def _schedule_cache_sweep():
	"""Sweeps the session cache now and once a day after that."""
	sweep_cache()
	timer = threading.Timer(24 * 60 * 60, _schedule_cache_sweep)
	timer.daemon = True
	timer.start()

def save_container_update_status(image_with_tag, container_name, has_update, host_id=None, versions=None):
	"""
	Records whether `container_name` has a pending update.

	`has_update` is a boolean, or None to forget what was known. 4.x stored the
	translated status message here instead and detected pending updates by
	looking for the current language's wording inside it, which meant changing
	the language silently emptied the cache.
	"""
	if has_update is None:
		store.forget_update_status(host_id or LOCAL_HOST_ID, container_name)
		return
	store.set_update_status(
		host_id or LOCAL_HOST_ID,
		container_name,
		image_with_tag,
		has_update,
		checked_at=datetime.now().isoformat(timespec="seconds"),
		versions=versions if has_update else None,
	)

def read_container_update_status(image_with_tag, container_name, host_id=None):
	"""
	Whether `container_name` has a pending update: True, False, or None when
	nothing usable is cached.

	None also covers an entry recorded against a different image, since a tag
	change makes what was cached say nothing about what runs now.
	"""
	return store.update_status(host_id or LOCAL_HOST_ID, container_name, image_with_tag)

# Telegram refuses a message over 4096 characters. A long list of updates
# keeps its header and as many lines as fit, and says how many it left out.
AVAILABLE_UPDATES_TEXT_BUDGET = 3500


def pull_image_once(client, image_with_tag, container, pulled):
	"""
	The image a container would update to, pulled once per image and platform
	for as long as the caller keeps `pulled`. A failure is kept too and raised
	again, so the rest of that image's containers do not ask a second time.
	"""
	pull_key = (image_with_tag, container_platform(container))
	if pull_key not in pulled:
		try:
			pulled[pull_key] = pull_image(client, image_with_tag, container)
		except Exception as pull_error:
			pulled[pull_key] = pull_error
	if isinstance(pulled[pull_key], Exception):
		raise pulled[pull_key]
	return pulled[pull_key]


def registry_update(client, host_id, container, image_with_tag, pulled):
	"""
	Whether the registry has a newer image than the one a container runs, and
	the versions it would go from and to: (has_update, versions), the second
	None when there is no update. Raises when the image cannot be pulled.

	The one comparison behind the periodic check, /checkupdate on a container
	and on a whole project, which had a copy each. The pulled image stays on
	the host, so the update that follows does not download it again.
	"""
	local_image = container.image.id
	remote_image = pull_image_once(client, image_with_tag, container, pulled)
	if not remote_image or not remote_image.id:
		raise docker.errors.ImageNotFound(f"No image came back for {image_with_tag}")
	short = lambda image_id: image_id.replace('sha256:', '')[:CONTAINER_ID_LENGTH]
	debug(f"Checking update: {container.name} ({image_with_tag}): LOCAL IMAGE [{short(local_image)}] - REMOTE IMAGE [{short(remote_image.id)}]")
	if local_image == remote_image.id or same_running_manifest(client, container, local_image, remote_image):
		return False, None
	debug(f"{container.name} update detected! Keeping downloaded image [{short(remote_image.id)}] for upcoming update")
	return True, (running_version(host_id, container), available_version(remote_image, image_with_tag))


def announce_own_update(ref, name, versions=None):
	"""The message for the bot's own update, apart from the list: updating it recreates the bot halfway through."""
	host_id = ref_host(ref)
	markup = InlineKeyboardMarkup(row_width=1)
	markup.add(InlineKeyboardButton(get_text("button_update"), callback_data=f"confirmUpdate|{ref}", style=buttons.BLUE))
	sent = send_message(message=f'{get_text("available_update")}\n'
						f'{by_host([(host_id, container_line(name, *(versions or store.update_versions(host_id, name) or ()), opens=f"confirmUpdate|{ref}"))])}', reply_markup=markup)
	if sent:
		save_container_refs(sent.chat.id, sent.message_id, [(ref, name)])


def send_update_list(pairs, header=None, back=None):
	"""
	The message listing several pending updates, with a button each to tick
	and the ones that update them: what a pass of the checks announces, what
	/updateall answers and what checking a whole project ends in.

	One builder for the three, the same the toggles repaint with: a keyboard
	assembled by hand drifts from the one that replaces it on the first tap.
	`header` is its first line when it is not the fleet's: the chat is the
	record of what was checked, and a project's list read like everyone's.
	`back` is what goes back to the list of /checkupdate, when it was checked
	from there: with none of its own, it went two screens back, to /start.
	"""
	# As they are now, for a list that is painted whole again on each tap: it
	# says what was found, whatever has been updated since.
	shown = {"header": header, "back": back, "versions": {ref: store.update_versions(ref_host(ref), name) for ref, name in pairs}}
	text, markup = update_list_screen(pairs, set(), shown=shown)
	message = send_message(message=text, reply_markup=markup)
	if message:
		save_update_data(message.chat.id, message.message_id, pairs, shown=shown, at_once=False)
		# The name cache the callback parser reads, written from the
		# references themselves: they already carry host and name, and the
		# list can span machines, so one host id would mislabel the rest.
		save_container_refs(message.chat.id, message.message_id, pairs)
	return message


def update_list_screen(pairs, selected, message_id=None, page=0, shown=None, at_once=False):
	"""
	A list of updates: its text and the buttons under it. With several hosts,
	the containers to tick are in the text, each under its host. `shown` is what
	it was sent with, header, versions and way back, and `at_once` as in
	save_update_data.
	"""
	header, versions, back = ((shown or {}).get(part) for part in ("header", "versions", "back"))
	page, _pages = update_keyboard_page(pairs, page)
	markup = build_generic_keyboard(pairs, selected, message_id, "Update", page, at_once)
	if back:
		*rows, last = markup.keyboard
		markup = _add_navigation(InlineKeyboardMarkup(row_width=markup.row_width, keyboard=[
			*rows, [button for button in last if button.callback_data != "cerrar"]]), back)
	if not spans_hosts(pairs):
		return available_updates_text(pairs, header, versions), markup
	start = page * UPDATE_KEYBOARD_PAGE_SIZE
	on_page = pairs[start:start + UPDATE_KEYBOARD_PAGE_SIZE]
	toggles = {}
	for (ref, _name), toggle in zip(on_page, _toggles(pairs, selected, "Update", page)):
		toggles.setdefault(ref_host(ref), []).append(toggle)
	rows = {host_id: buttons.rows(row, button_columns(), about=host_registry.alias(host_id)) for host_id, row in toggles.items()}
	return available_updates_text(on_page, header or get_text("available_updates", len(pairs)), versions, rows) + "\n<hr/>", markup

def repaint_update_list(chat_id, message_id, pairs, selected, page):
	"""Shows what is ticked in a list of updates, and the page it is on, straight away."""
	data = read_cache_item(f"update_data_{chat_id}_{message_id}") or {}
	text, markup = update_list_screen(pairs, selected, message_id, page, data.get("shown"), ticked_at_once(data))
	if spans_hosts(pairs):
		edit_message_text_sync(text, chat_id, message_id, reply_markup=markup)
	else:
		edit_message_reply_markup_sync(chat_id, message_id, reply_markup=markup)

def repaint_update_list_whole(chat_id, message_id):
	"""Paints a list of updates again, text and all, as it is now. False when it is not known any more, or what it was sent with."""
	data = read_cache_item(f"update_data_{chat_id}_{message_id}") or {}
	pairs, selected = load_update_data(chat_id, message_id)
	if not pairs or not data.get("shown"):
		return False
	text, markup = update_list_screen(pairs, selected, message_id, data.get("page", 0), data["shown"], ticked_at_once(data))
	edit_message_text(text, chat_id, message_id, reply_markup=markup)
	return True

def repaint_if_nothing_ticked(chat_id, message_id):
	"""For a list whose last one ticked was unticked meanwhile: there is nothing to do, and it is still good."""
	pairs, selected = load_update_data(chat_id, message_id)
	if not pairs or selected:
		return False
	repaint_update_list(chat_id, message_id, pairs, selected, load_update_page(chat_id, message_id))
	return True

def containers_on(host_id):
	"""A host's containers. Raises HostUnavailable when it cannot say, whether it gives no client or one that fails on the next call."""
	owner = manager(host_id)
	try:
		return owner.list_containers()
	except host_registry.HostUnavailable:
		raise
	except Exception as e:
		warning(f"Could not list the containers of {host_alias(host_id)}: {e}")
		disconnect_host(host_id)
		raise host_registry.HostUnavailable(host_id, str(e))

def send_host_updates(host_id):
	"""
	The updates waiting on a host, from how many /list says there are. Only
	its own, and that there are none left if so: with another host's in their
	place nothing said why. Raises HostUnavailable when it does not answer.
	"""
	pairs = pending_updates([({"id": host_id}, None, containers_on(host_id))])
	send_update_list(pairs) if pairs else say_all_updated(host_id)


def send_host_picker(action_type, host_id):
	"""
	The containers of a host an action is offered for, from how many /list says
	there are. Only its own, as in send_host_updates, and that there are none
	left if so. Raises HostUnavailable when it does not answer.
	"""
	containers = containers_on(host_id)
	if offered_containers(action_type, host_id, containers):
		_send_picker_for_host(host_registry.host(host_id), containers, action_type, name_host=not host_registry.is_single_host())
	else:
		nothing_to_show(host_label(host_id) + get_text(PICKER_ACTIONS[action_type]["empty_key"]), silent=[])


# How often, at most, the line saying how far a project's check has got is
# repainted.
PROJECT_CHECK_PROGRESS_EVERY = 1


def check_project_updates(project_name, host_id=None, back=None):
	"""
	Checks every container of a Compose project for an update, and answers
	once: the /updateall list with the ones that have it, or that the project
	is up to date. Checking them one by one was a tap and two messages each.

	As the check of one container, it looks at the stopped ones too, whatever
	the setting says about the periodic checks. The ones set to be ignored
	are left out: the list could not update them.

	A project of fifteen services on fifteen images is a minute of pulls, so
	the line that says it is working counts them. `back` as in send_update_list.
	"""
	host_id = host_id or host_registry.local_host_id()
	project = html.escape(str(project_name))
	project_info = project_on(host_id, project_name)
	if not project_info:
		dead_end(f'{host_label(host_id)}{get_text("error_project_not_found", project)}')
		return
	owner = manager(host_id)
	containers = [container for container in sort_containers_by_priority(project_info.containers, host_id)
				  if update_mode(host_id, container.name, container.labels)[0] != "ignore"]
	progress = lambda done: get_text("checking_project_updates", project, f"{done}/{len(containers)}")
	loading = send_message(message=progress(0))
	try:
		pending, failed = _check_each([(owner, container) for container in containers], progress, loading)
	finally:
		if loading:
			leave_message(loading.message_id)

	if pending:
		send_update_list(pending, get_text("available_updates_project", len(pending), project), back)
	elif not failed:
		send_message(message=f'{host_label(host_id)}{get_text("already_updated_project", project)}',
					reply_markup=_add_navigation(InlineKeyboardMarkup(row_width=1), back) if back else None)
	if failed:
		names = ", ".join(html.escape(name) for name in failed)
		send_message(message=f'{host_label(host_id)}{failure_text("error_checking_project_updates", names)}',
					reply_markup=_add_navigation(InlineKeyboardMarkup(row_width=1), back) if back and not pending else None)


# Held while the whole fleet is being checked because someone asked: another
# press would pull the same images again.
_checking_all = threading.Lock()

def check_all_updates(back=None):
	"""
	Checks every container of every host for an update now, and answers as
	/updateall does. As the check of a project: the stopped ones too, and not
	the ones set to be ignored.

	On a thread of its own. It is minutes with a big fleet, and there are few
	to attend whatever else is asked of the bot meanwhile. `back` as in
	send_update_list.
	"""
	if not _checking_all.acquire(blocking=False):
		dead_end(get_text("checking_already"), back=back)
		return
	chat, thread = get_reply_chat_id(), getattr(_reply_context, "thread_id", None)
	origin = pending_start_origin()
	try:
		loading = send_message(message=get_text("checking_all_updates", "…"))
	except Exception:
		_checking_all.release()
		raise

	def run():
		try:
			set_reply_context(chat, thread)
			hand_over_start_menu(chat, origin)
			sections = hosts_with_containers()
			items = [(owner, container) for entry, owner, containers in sections
					for container in sort_containers_by_priority(containers, entry["id"])
					if update_mode(entry["id"], container.name, container.labels)[0] != "ignore"]
			progress = lambda done: get_text("checking_all_updates", f"{done}/{len(items)}")
			pending, failed = _check_each(items, progress, loading)
			if pending or failed:
				# With nothing of either, say_all_updated names them.
				failed += [f"🖥️ {host_registry.alias(entry['id'])}" for entry in unreachable_hosts(sections)]
			if loading:
				leave_message(loading.message_id, loading.chat.id)
			if pending:
				send_update_list(pending, back=back)
			elif not failed:
				say_all_updated(back=back)
			if failed:
				send_message(message=failure_text("error_checking_project_updates", ", ".join(html.escape(name) for name in failed)),
							reply_markup=_add_navigation(InlineKeyboardMarkup(row_width=1), back) if back and not pending else None)
		except Exception as e:
			error(f"Could not check every container for updates: [{e}]")
			if loading:
				leave_message(loading.message_id, loading.chat.id)
			dead_end(failure_text("error_callback_processing"), back=back)
		finally:
			_checking_all.release()
			drop_vacant_message()
			clear_reply_context()

	threading.Thread(target=run, name="check-all", daemon=True).start()


def _check_each(items, progress, loading):
	"""
	Checks some (manager, container) for an update, one after another, saying
	in `loading` how far it has got. The ones that have it, as [reference,
	name], and the names of the ones that could not be checked.
	"""
	painted = time.monotonic()
	pending, failed, pulled = [], [], {}
	for done, (owner, container) in enumerate(items):
		host_id = owner.host_id
		# How far it has got, on the line that is already there. Not more
		# than once a second: services on one image are checked in no
		# time, and Telegram limits how often a message is edited.
		if loading and done and time.monotonic() - painted >= PROJECT_CHECK_PROGRESS_EVERY:
			edit_message_text(progress(done), loading.chat.id, loading.message_id)
			painted = time.monotonic()
		image_with_tag = ''
		try:
			if getattr(container, "listed", False):
				container.reload()
			image_with_tag = container.attrs['Config']['Image']
			has_update, versions = registry_update(owner.client, host_id, container, image_with_tag, pulled.setdefault(host_id, {}))
		except Exception as e:
			# What was known about it stays as it was, as in the periodic check.
			error(f"Could not check update for {container.name} ({image_with_tag or '?'}) "
				  f"on {host_registry.alias(host_id)}: [{e}]")
			failed.append(container.name)
			continue
		save_container_update_status(image_with_tag, container.name, has_update, host_id, versions)
		if has_update:
			pending.append([container_ref(host_id, container), container.name])
	return pending, failed


def available_updates_text(pairs, header=None, versions=None, rows=None):
	"""
	The announcement of several updates: how many, and what each one goes
	from and to — the buttons only have room for the names. Tapping one here
	shows what changes before choosing it. `versions` are the ones of each, by
	its reference, and `rows` the buttons of each host.
	"""
	header = header or get_text("available_updates", len(pairs))
	entries = []
	left_out = 0
	used = len(header)
	for index, (ref, name) in enumerate(pairs):
		host_id = ref_host(ref)
		line = container_line(name, *((versions or {}).get(ref) or store.update_versions(host_id, name)), opens=f"confirmUpdate|{ref}")
		# A host's heading costs room too; counted generously, once per line.
		size = buttons.length("".join(line)) + len("<tr><td></td><td></td></tr>\n")
		if used + size + 40 > AVAILABLE_UPDATES_TEXT_BUDGET:
			left_out = len(pairs) - index
			break
		entries.append((host_id, line))
		used += size
	if not entries and not rows:
		return header
	text = f"{header}\n{by_host(entries, rows)}"
	return f"{text}\n\n… (+{left_out})" if left_out else text


def running_version(host_id, container):
	"""
	The version a container runs, or None when its image does not say.

	The bot knows its own without asking: the images published before it
	carried the label do not have it, and it would otherwise announce its own
	update without the number it is updating from.
	"""
	if is_own_container(host_id, container.id, container.name):
		return VERSION
	config = (container.attrs or {}).get('Config') or {}
	reference = config.get('Image', '')
	# From the image, not from the container's own labels: 4.x copied every
	# label of the image onto the containers it recreated, the version among
	# them, and those containers kept announcing the version they had then.
	try:
		image_config = (container.image.attrs or {}).get('Config') or {}
	except Exception as e:
		debug(f"Could not read the image of {container.name}: {e}")
		image_config = None
	if isinstance(image_config, dict):
		return image_version(image_config, image_repository(reference))
	return image_version(config, image_repository(reference))


def available_version(image, reference):
	"""The version a pulled image carries, or None."""
	try:
		config = (image.attrs or {}).get('Config') or {}
	except Exception:
		return None
	return image_version(config, image_repository(reference))


def update_status_text(has_update):
	"""
	The status line shown for a container, rendered from the cached boolean at
	display time so it always comes out in the language configured now.
	"""
	if has_update is True:
		return get_text("NEED_UPDATE_CONTAINER_TEXT")
	if has_update is False:
		return get_text("UPDATED_CONTAINER_TEXT")
	return ""

def ticked_at_once(data):
	"""
	Whether what is ticked in an update list was so in one tap, from what
	save_update_data kept. A list from before that was kept says nothing: with
	everything ticked, it is taken for it.
	"""
	return bool(data.get("at_once", bool(data.get("selected")) and len(data["selected"]) == len(data.get("containers") or ())))

def list_ticked_at_once(chat_id, message_id):
	return ticked_at_once(read_cache_item(f"update_data_{chat_id}_{message_id}") or {})

def ticked_code(selected):
	"""What stands for some containers ticked in a list, short enough for a button: the same ones, the same code."""
	return short_hash(",".join(sorted(selected)), 8)

def save_update_data(chat_id, message_id, containers, selected=None, page=0, shown=None, at_once=None):
	"""
	`shown` is what the list was sent with, and `at_once` whether what is
	selected was in one tap, with "mark all". Both stay as they were when they
	are not given.
	"""
	if selected is None:
		selected = set()
	before = read_cache_item(f"update_data_{chat_id}_{message_id}") or {}
	if shown is None:
		shown = before.get("shown")
	if at_once is None:
		at_once = ticked_at_once(before)
	data = {
		"containers": containers,
		"selected": selected,
		"page": page,
		"shown": shown,
		"at_once": at_once,
	}
	write_cache_item(f"update_data_{chat_id}_{message_id}", data)

def load_update_page(chat_id, message_id):
	"""The page an update list is showing, 0 for one saved before there were pages."""
	data = read_cache_item(f"update_data_{chat_id}_{message_id}")
	return data.get("page", 0) if isinstance(data, dict) else 0

def load_update_data(chat_id, message_id):
	data = read_cache_item(f"update_data_{chat_id}_{message_id}")
	if data is None or not isinstance(data, dict):
		return [], set()
	containers = data.get("containers", [])
	selected = data.get("selected", set())
	if not isinstance(selected, set):
		selected = set(selected)
	# Reject pre-upgrade format (list of plain names instead of [id, name] pairs)
	if containers and not all(isinstance(e, (list, tuple)) and len(e) >= 2 for e in containers):
		return [], set()
	return containers, selected

def listed_update_name(chat_id, message_id, reference):
	"""The name an update list shows for a reference, or None when it is not one of its."""
	containers, _selected = load_update_data(chat_id, message_id)
	for entry in containers:
		if entry[0] == reference:
			return entry[1]
	return None

def selected_in_order(containers, selected):
	"""
	The selected references, in the order the list shows them.

	The selection is a set, so it has no order of its own. The list does —
	host by host, the way it was gathered — and both the confirmation and the
	updates themselves follow it, so neither jumps between machines.
	"""
	return [cid for cid, _cname in containers if cid in selected]

def clear_update_data(chat_id, message_id):
	delete_cache_item(f"update_data_{chat_id}_{message_id}")

# Serialises every read-modify-write of an update list. Two quick taps on the
# toggles each read the selection before the other wrote it, and one was lost;
# two on "confirm" each found the list still there and ran the batch twice.
update_data_lock = threading.Lock()

def take_update_data(chat_id, message_id, said=None, at_once=True):
	"""
	An update list's containers and selection, forgotten in the same step.

	For what acts on the list rather than repaints it: whoever takes it is the
	only one who gets it, so a second tap finds nothing left to run.

	`said` is the ticked_code of the button pressed. None, and nothing taken,
	when the ones ticked are not those any more, or without `at_once`, when they
	were so in one tap.
	"""
	with update_data_lock:
		containers, selected = load_update_data(chat_id, message_id)
		if said is not None and containers and (
				ticked_code(selected) != said or not at_once and list_ticked_at_once(chat_id, message_id)):
			return None
		clear_update_data(chat_id, message_id)
	return containers, selected

def expire_update_list(call_id, chat_id, message_id):
	"""
	Says an update list can no longer be used, and takes its buttons away.

	Its data goes after a week untouched, or with an upgrade from 4.x. Until
	now a tap then repainted a keyboard with no containers on it, and
	confirming updated nothing without a word. The daemon marks what it
	announced as notified, so that message was the only way in, and silence
	looked like the updates having been applied.
	"""
	answer_callback_quietly(call_id, text=get_text("update_list_expired"), show_alert=True)
	edit_message_reply_markup(chat_id, message_id, reply_markup=None)

# Generic cache helpers
def _save_cache(prefix, identifier, value):
	"""Generic save to cache with prefix and identifier"""
	key = f"{prefix}_{identifier}"
	write_cache_item(key, value)

def _load_cache(prefix, identifier):
	"""Generic load from cache with prefix and identifier"""
	key = f"{prefix}_{identifier}"
	return read_cache_item(key)

def _clear_cache(prefix, identifier):
	"""Generic clear from cache with prefix and identifier"""
	key = f"{prefix}_{identifier}"
	delete_cache_item(key)

# Generic keyboard helpers
def create_simple_keyboard(button_text_key, callback_data="cerrar", row_width=1):
	"""Create a simple keyboard with one button"""
	markup = InlineKeyboardMarkup(row_width=row_width)
	markup.add(InlineKeyboardButton(get_text(button_text_key), callback_data=callback_data))
	return markup

def create_confirm_keyboard(confirm_callback, confirm_text_key="button_confirm", back_callback=PREVIOUS_SCREEN, style=buttons.GREEN):
	"""The keyboard of a confirmation: go ahead —red when it deletes—, back to where it was asked from, or out."""
	return question_keyboard(InlineKeyboardButton(get_text(confirm_text_key), callback_data=confirm_callback, style=style),
							back_callback=back_callback)

# Command cache functions
def save_command_cache(command):
	command_id = uuid.uuid4().hex[:8]
	_save_cache("exec", command_id, command)
	return command_id

def load_command_cache(command_id):
	return _load_cache("exec", command_id)

def clear_command_cache(command_id):
	_clear_cache("exec", command_id)

_command_take_lock = threading.Lock()

def take_command_cache(command_id):
	"""
	The command waiting to be confirmed, handed out once.

	Read and cleared in one step: done apart, a double tap on Confirm let both
	presses read it before either cleared it, and the command ran twice.
	"""
	with _command_take_lock:
		command = load_command_cache(command_id)
		clear_command_cache(command_id)
	return command

# Command request state functions
def save_command_request_state(user_id, containerId, containerName, deleteMessage):
	value = {"containerId": containerId, "containerName": containerName, "deleteMessage": deleteMessage}
	_save_cache("pending_command", user_id, asked_here(value))

def load_command_request_state(user_id):
	return _load_cache("pending_command", user_id)

def clear_command_request_state(user_id):
	_clear_cache("pending_command", user_id)

# Port check request state functions
def save_port_check_request_state(user_id, deleteMessage, host_id=None):
	value = {"deleteMessage": deleteMessage,
			"host": host_id or host_registry.local_host_id()}
	_save_cache("pending_port_check", user_id, asked_here(value))

def load_port_check_request_state(user_id):
	return _load_cache("pending_port_check", user_id)

def clear_port_check_request_state(user_id):
	_clear_cache("pending_port_check", user_id)

def save_container_refs(chat_id, message_id, pairs):
	"""
	Remembers a set of (reference, name) pairs for a message.

	Used where the buttons on one message point at containers on different
	hosts, which the per-host variant cannot express.
	"""
	from datetime import datetime
	write_cache_item(f"containers_{chat_id}_{message_id}", {
		"_timestamp": datetime.now().isoformat(),
		"containers": {ref: name for ref, name in pairs},
	})


def save_container_cache(chat_id, message_id, containers, host_id=None):
	"""
	Remembers which container each button on a message refers to, for 7 days.

	Keyed by reference rather than by short id: the same five characters can
	name a different container on another host, so a bare id would let a
	button resolve to the wrong machine's container.
	"""
	host_id = host_id or host_registry.local_host_id()
	from datetime import datetime
	cache_data = {
		"_timestamp": datetime.now().isoformat(),
		# Which machine the message is about, for the buttons that carry no
		# reference of their own: "Back" from a project has to return to the
		# list of the host it came from, not to the local one.
		"host": host_id,
		"containers": {}
	}
	for container in containers:
		cache_data["containers"][container_ref(host_id, container)] = container.name

	write_cache_item(f"containers_{chat_id}_{message_id}", cache_data)

def message_host(chat_id, message_id):
	"""
	The host a menu message is about, or None when the bot no longer knows.

	Messages cached before the host was stored still say it through their
	references, which all point at the same machine.
	"""
	cache_data = read_cache_item(f"containers_{chat_id}_{message_id}")
	if not cache_data:
		return None
	if cache_data.get("host"):
		return cache_data["host"]
	for reference in cache_data.get("containers", {}):
		if ":" in reference:
			return ref_host(reference)
	return None

def load_container_name(chat_id, message_id, container_id):
	"""
	Obtiene el nombre de un contenedor desde la caché

	Args:
		chat_id: ID del chat
		message_id: ID del mensaje
		container_id: ID corto del contenedor

	Returns:
		str: Nombre del contenedor o None si no está en caché o expiró
	"""
	from datetime import datetime, timedelta
	cache_data = read_cache_item(f"containers_{chat_id}_{message_id}")

	if cache_data is None:
		return None

	# Check expiry (7 days)
	if "_timestamp" in cache_data:
		try:
			timestamp = datetime.fromisoformat(cache_data["_timestamp"])
			if datetime.now() - timestamp > timedelta(days=7):
				clear_container_cache(chat_id, message_id)
				return None
		except:
			pass

	names = cache_data.get("containers", {})
	if container_id in names:
		return names[container_id]
	# Entries written before hosts existed are keyed by bare short id, and a
	# button from one of those messages still has to resolve.
	return names.get(ref_id(container_id))

def clear_container_cache(chat_id, message_id):
	"""Clears the container cache for a message"""
	delete_cache_item(f"containers_{chat_id}_{message_id}")

def save_multi_action(chat_id, message_id, action, level=1, project=None, done=None, host_id=None):
	"""
	Stores the multi-action session attached to a /run, /stop or /restart menu.

	While this session exists the menu message is kept alive after every press:
	the action runs and the keyboard is rebuilt from the real Docker state, with
	what was already restarted marked with a check.

	Args:
		chat_id: Chat ID
		message_id: ID of the menu message
		action: 'Run', 'Stop' or 'Restart'
		level: 1 for the top-level list, 2 for a Compose project list
		project: Project name when level is 2
		done: Set of container names already acted upon (successfully)
	"""
	from datetime import datetime
	write_cache_item(f"multi_action_{chat_id}_{message_id}", {
		"_timestamp": datetime.now().isoformat(),
		"action": action,
		"level": level,
		"project": project,
		# Which host the menu is showing. Without it the repaint after every
		# press rebuilt from the local host, so acting on a remote container
		# swapped the list for the local machine's.
		"host": host_id or host_registry.local_host_id(),
		"done": set(done) if done else set()
	})

def load_multi_action(chat_id, message_id):
	"""Returns the multi-action session for a message, or None if absent/expired."""
	from datetime import datetime, timedelta
	data = read_cache_item(f"multi_action_{chat_id}_{message_id}")
	if not isinstance(data, dict) or not data.get("action"):
		return None

	# Same 7 day expiry as the container name cache
	timestamp = data.get("_timestamp")
	if timestamp:
		try:
			if datetime.now() - datetime.fromisoformat(timestamp) > timedelta(days=7):
				clear_multi_action(chat_id, message_id)
				return None
		except:
			pass

	if not isinstance(data.get("done"), set):
		data["done"] = set(data.get("done") or [])
	# A session started before hosts existed carries no host, and means the
	# local one.
	data.setdefault("host", host_registry.local_host_id())
	return data

def clear_multi_action(chat_id, message_id):
	"""Clears the multi-action session for a message"""
	delete_cache_item(f"multi_action_{chat_id}_{message_id}")

def find_container_id_on_host(host_id, container_name):
	"""
	The short id of a container by name, on one host only.

	Deliberately not a search across hosts: this resolves the id of a button
	whose container was recreated, and the button already says which machine
	it meant. Searching everywhere could land the action on a container of the
	same name on a different host, which is the one mistake in all of this
	that would be both silent and destructive.
	"""
	return locate_container_on_host(host_id, container_name)[0]


def locate_container_on_host(host_id, container_name):
	"""
	As find_container_id_on_host, telling apart a host that did not answer.

	Returns (short id or None, why the host could not be asked or None). A
	host that is down says nothing about whether the container is there.
	"""
	try:
		owner = manager(host_id)
	except host_registry.HostUnavailable as e:
		debug(f"Cannot reach host {host_id} to look up {container_name}: {e.reason}")
		return None, e.reason
	try:
		container = owner.container_named(container_name)
	except Exception as e:
		debug(f"Could not look up {container_name} on {host_id}: {e}")
		return None, str(e)
	return (container.id[:CONTAINER_ID_LENGTH] if container is not None else None), None

def name_by_reference(ref, drawn_at):
	"""
	The name of the container a reference points at, telling apart a host
	that did not answer: (name or None, why the host could not be asked or
	None). As locate_container_on_host does going the other way.

	`drawn_at` is when the message with the button was last drawn, as
	Telegram dates it. With no name to go by, the five characters of the ID
	are all there is, and a container created since can share them: the
	press —a stop, a delete— landed on that one. One created after the
	button cannot be the one it meant, so it is taken for the button's
	container being gone.
	"""
	try:
		owner = manager_for(ref)
	except host_registry.HostUnavailable as e:
		debug(f"Cannot reach the host for {ref}: {e.reason}")
		return None, e.reason
	try:
		container = owner.client.containers.get(ref_id(ref))
		created = _parse_docker_time((container.attrs or {}).get("Created"))
		if created is None or int(created.timestamp()) > drawn_at:
			debug(f"{ref} now finds {container.name}, not created before the button: not the one it meant")
			return None, None
		return container.name, None
	except docker.errors.NotFound:
		return None, None
	except docker.errors.APIError as e:
		if e.status_code == 400:
			# "multiple IDs found with provided prefix": the host answered,
			# and which container the button meant cannot be told.
			debug(f"Could not tell which container {ref} is: {e}")
			return None, None
		debug(f"Could not look up {ref}: {e}")
		return None, str(e)
	except Exception as e:
		debug(f"Could not look up {ref}: {e}")
		return None, str(e)

def short_hash(text, length=30):
	hash_obj = hashlib.sha256(text.encode())
	return hash_obj.hexdigest()[:length]

# --- Project-name hashing for callback_data (avoid 64-byte Telegram limit) ---
PROJECT_HASH_CACHE_KEY = "project_hash_map"
PROJECT_HASH_LENGTH = 8
_project_hash_lock = threading.Lock()  # Atomic read-modify-write for the mapping

def register_project_hash(project_name, host_id=None):
	"""
	Returns a short hash standing for a project on a host, remembering the
	mapping.

	The host goes into the hash, not just into the stored value: two machines
	can run a project of the same name, and hashing only the name would give
	both the same button.
	"""
	if not project_name:
		return project_name
	host_id = host_id or host_registry.local_host_id()
	h = short_hash(f"{host_id}{CONTAINER_REF_SEPARATOR}{project_name}", PROJECT_HASH_LENGTH)
	entry = {"host": host_id, "name": project_name}
	with _project_hash_lock:
		mapping = read_cache_item(PROJECT_HASH_CACHE_KEY) or {}
		if mapping.get(h) != entry:
			mapping[h] = entry
			write_cache_item(PROJECT_HASH_CACHE_KEY, mapping)
	return h

def resolve_project_hash(value):
	"""
	Resolves a hash back to (host_id, project_name), or (None, None).

	Entries written before hosts existed are bare strings, and mean the local
	host: a button from an older message still has to work.
	"""
	if not value:
		return None, None
	mapping = read_cache_item(PROJECT_HASH_CACHE_KEY) or {}
	entry = mapping.get(value)
	if entry is None:
		return None, None
	if isinstance(entry, str):
		return host_registry.local_host_id(), entry
	return entry.get("host") or host_registry.local_host_id(), entry.get("name")

def pull_image(client, image, container):
	"""
	Pulls an image for the platform the container runs, not the host's.

	Without it a container forced to `linux/amd64` on an ARM machine was
	compared against the ARM image: on the classic image store, an update
	announced on every check that, once applied, switched its architecture.
	"""
	platform = container_platform(container) if container is not None else None
	# Checked: the SDK's own pull ignores an error the daemon reports midway
	# —a full disk, a dropped layer— and hands back the image already here,
	# which read as "up to date".
	return pull_checked(client, image, platform=platform)


def same_running_manifest(client, container, local_id, image):
	"""
	Whether `container`, running the image `local_id`, already runs `image`.

	By id first, which is all the classic image store needs: there an id is
	the platform's own. With containerd's store, the default on new installs,
	an id is the digest of the multi-platform index, which changes when its
	author republishes any one platform: compared alone, it announced an
	update "X → X" that changed nothing here, and applying it recreated the
	container for nothing. The manifest the container runs is in its
	ImageManifestDescriptor (API 1.48); the index's manifests only come in
	an inspect that asks for them, which docker-py's inspect_image cannot.
	"""
	if local_id == getattr(image, "id", None):
		return True
	digest = ((container.attrs or {}).get("ImageManifestDescriptor") or {}).get("digest")
	if not isinstance(digest, str) or not digest:
		return False
	try:
		api = client.api
		attrs = api._result(api._get(api._url("/images/{0}/json", image.id), params={"manifests": "1"}), True)
	except Exception as e:
		debug(f"Could not read the manifests of {image.id}: {e}")
		return False
	for manifest in (attrs.get("Manifests") if isinstance(attrs, dict) else None) or []:
		if not isinstance(manifest, dict) or manifest.get("Kind", "image") != "image":
			continue
		if digest in (manifest.get("ID"), (manifest.get("Descriptor") or {}).get("digest")):
			return True
	return False


def generate_docker_compose(container):
	"""
	Builds the docker-compose of a container.

	Reuses `extract_container_config`, the same extractor every update relies
	on, so the compose reflects what the user actually configured instead of
	re-reading a handful of `attrs` fields: values inherited from the image
	(PATH, the image ENTRYPOINT, its LABELs...) are already filtered out there.
	"""
	config = extract_container_config(container)
	name_shared_namespaces(container.client, config)
	compose_text = ComposeGenerator(container.name, config).to_yaml()
	# The bot's own token is the one secret the file does not need to carry:
	# whoever recreates the bot from it has it in their .env already, and
	# compose fills it in. Sent in the clear, it stayed in the chat history,
	# readable by anyone in the group. Replaced after the dump, which escapes
	# every `$` it is given.
	if TELEGRAM_TOKEN and TELEGRAM_TOKEN in compose_text:
		compose_text = compose_text.replace(TELEGRAM_TOKEN, "${TELEGRAM_TOKEN}")
	return compose_text

# ============================================================================
# INTERNAL TELEGRAM FUNCTIONS (without queue)
# ============================================================================
def _rich_or_plain(rich, plain):
	"""
	rich(), or plain() when Telegram does not take the message as a rich one:
	the same screen with its buttons under it, so nobody is left without them.
	"""
	try:
		return rich()
	except telebot.apihelper.ApiTelegramException as e:
		reason = str(e).lower()
		if e.error_code != 400 or _is_message_not_modified(e) or any(gone in reason for gone in (
				"message to edit not found", "message can't be edited", "chat not found", "message thread not found")):
			raise
		warning(f"Telegram refused a rich message, trying it as a plain one: {e}")
		return plain()

def _send_message_direct(chat_id, message, reply_markup, parse_mode, disable_web_page_preview, message_thread_id=None, silent=False):
	"""Sends a message directly without using the queue"""
	where = {} if message_thread_id is None else {"message_thread_id": message_thread_id}
	if silent:
		where["disable_notification"] = True

	def plain():
		return bot.send_message(chat_id, buttons.plain_html(message), parse_mode=parse_mode, reply_markup=buttons.plain_markup(message, reply_markup), disable_web_page_preview=disable_web_page_preview, **where)

	try:
		if message is None:
			message = ""
		if buttons.needs_rich(message, reply_markup):
			sent = _rich_or_plain(lambda: bot.send_rich_message(chat_id, buttons.rich_message(message, reply_markup), **where), plain)
		else:
			sent = plain()
		note_sent(chat_id, sent)
		note_shown(chat_id, getattr(sent, "message_id", None), message)
		return sent
	except Exception as e:
		error(f"Error sending message to chat {chat_id}. Message: [{str(message)}]. Error: [{str(e)}]")
		raise

def _send_document_direct(chat_id, document, reply_markup, caption, parse_mode, message_thread_id=None, silent=False):
	"""Sends a document directly without using the queue"""
	try:
		# La cola reintenta con el mismo objeto: sin rebobinarlo, el segundo
		# intento leería un fichero ya consumido y mandaría uno vacío.
		if hasattr(document, "seek"):
			document.seek(0)
		where = {} if message_thread_id is None else {"message_thread_id": message_thread_id}
		if silent:
			where["disable_notification"] = True
		sent = bot.send_document(chat_id, document=document, reply_markup=reply_markup, caption=buttons.plain_html(caption), parse_mode=parse_mode, **where)
		note_sent(chat_id, sent)
		return sent
	except Exception as e:
		error(f"Error sending document to chat {chat_id}. Error: [{e}]")
		raise

def _edit_into_document_direct(chat_id, message_id, document, reply_markup, caption, parse_mode):
	"""Turns a message —the one saying the file is coming— into the file."""
	document.seek(0)
	note_shown(chat_id, message_id, None)
	return bot.edit_message_media(telebot.types.InputMediaDocument(document, caption=buttons.plain_html(caption), parse_mode=parse_mode),
								chat_id=chat_id, message_id=message_id, reply_markup=reply_markup)

def _edit_with_file_direct(chat_id, message_id, text, document, reply_markup):
	"""Turns a message into a rich one with a file in it. None when Telegram refuses it, for the file to go alone."""
	document.seek(0)
	note_shown(chat_id, message_id, None)
	try:
		return bot.edit_message_text(chat_id=chat_id, message_id=message_id,
									rich_message=buttons.rich_message(text, reply_markup, file=document))
	except telebot.apihelper.ApiTelegramException as e:
		if e.error_code != 400:
			raise
		warning(f"Telegram refused a message with a file in it, sending the file alone: {e}")
		return None

def _delete_message_direct(chat_id, message_id, left=None, pressed=None):
	"""
	Deletes a message directly without using the queue. When Telegram no longer
	lets it, being over 48 hours old, it is left without buttons: saying `left`
	or, without it, what it says, which is `pressed` if the bot has started since.
	"""
	try:
		if chat_id and message_id:
			bot.delete_message(chat_id, message_id)
			note_screen(chat_id, message_id)
	except Exception as e:
		# Any other error is ignored: it may have been deleted already.
		if "can't be deleted" not in str(e).lower():
			return
		text = left or shown_text(chat_id, message_id) or pressed
		try:
			if text:
				_edit_message_text_direct(chat_id, message_id, buttons.without_buttons(text), "html", None)
			else:
				_edit_message_reply_markup_direct(chat_id, message_id, None)
			# Closed all the same: what ends later is not painted on it.
			note_screen(chat_id, message_id)
		except telebot.apihelper.ApiTelegramException as refused:
			# Somebody else's message, in a group where the bot is not an
			# administrator, is not its to edit either.
			if refused.error_code != 400:
				raise

def _is_message_not_modified(exception):
	"""
	True when Telegram rejected an edit because the message is already exactly
	what we are sending. It happens legitimately (e.g. re-restarting a container
	that is already marked as done in a multi-action menu) and must not go
	through the queue retry loop, which would stall every pending message.
	"""
	return "message is not modified" in str(exception).lower()

def _edit_message_text_direct(chat_id, message_id, text, parse_mode, reply_markup):
	"""Edits the text of a message directly without using the queue"""
	def plain():
		# Without previews, as every message is sent: an edit that does not
		# say so gets one, and an /info repainted from its button grew a
		# GitHub card under it.
		return bot.edit_message_text(buttons.plain_html(text), chat_id, message_id, parse_mode=parse_mode,
									 reply_markup=buttons.plain_markup(text, reply_markup),
									 link_preview_options=telebot.types.LinkPreviewOptions(is_disabled=True))

	try:
		if buttons.needs_rich(text, reply_markup):
			edited = _rich_or_plain(lambda: bot.edit_message_text(
				chat_id=chat_id, message_id=message_id, rich_message=buttons.rich_message(text, reply_markup)), plain)
			note_painted(chat_id, message_id)
		else:
			edited = plain()
		note_shown(chat_id, message_id, text)
		return edited
	except Exception as e:
		if _is_message_not_modified(e):
			debug(f"Message {message_id} already up to date, nothing to edit")
			return None
		debug(f"Could not edit message {message_id}: {e}")
		raise

def _paint_over_direct(chat_id, message_id, text, parse_mode, reply_markup, expected=None, press=None, leaves=False):
	"""
	Edits a message into another one. As _edit_message_text_direct, but what is
	already there counts as painted: only None means it has to be sent. And
	False that it shows another screen than `expected`, and stays: looked at
	here, one edit at a time, because two that wait for the same slow host end
	at once. With `leaves` it is for good, and what was kept of what it showed
	goes, only now that it is known to: the one that lost took from the one
	that won the list it was acting on.
	"""
	if expected is not None and _another_screen(chat_id, message_id, expected, press):
		return False
	if leaves:
		# What it is about to show has nothing to do with a menu left open
		# there, nor with a log being followed.
		clear_multi_action(chat_id, message_id)
		log_followers.drop(chat_id, message_id)
		forget_info(chat_id, message_id)
	edited = _edit_message_text_direct(chat_id, message_id, text, parse_mode, reply_markup) or _painted(chat_id, message_id)
	note_screen(chat_id, message_id, press)
	return edited

def _repaint_direct(chat_id, message_id, text, parse_mode, reply_markup, screen, press, gone=None):
	"""
	Paints the same screen again, unless the message shows another than
	`screen` by its turn, or `gone` says so: with others waiting before it, what
	was looked at when it was asked for is not what there is.
	"""
	if gone and gone() or screen is not None and _another_screen(chat_id, message_id, screen, press):
		return None
	return _edit_message_text_direct(chat_id, message_id, text, parse_mode, reply_markup)

def _open_screen_direct(chat_id, message_id, text, parse_mode, reply_markup, press):
	"""Edits a message into another screen, unless something pressed later is on it already; see superseded."""
	if press is None or screen_of(chat_id, message_id)[1][0] <= press[0]:
		_paint_over_direct(chat_id, message_id, text, parse_mode, reply_markup, press=press)

def _painted(chat_id, message_id):
	"""Stands in for the message Telegram did not hand back, being already as asked."""
	return SimpleNamespace(message_id=message_id, chat=SimpleNamespace(id=chat_id))

def _edit_message_reply_markup_direct(chat_id, message_id, reply_markup):
	"""Edits the markup of a message directly without using the queue"""
	try:
		return bot.edit_message_reply_markup(chat_id, message_id, reply_markup=reply_markup)
	except Exception as e:
		if _is_message_not_modified(e):
			debug(f"Markup of message {message_id} already up to date, nothing to edit")
			return None
		debug(f"Could not edit markup of message {message_id}: {e}")
		raise

# ============================================================================
# PUBLIC FUNCTIONS USING THE MESSAGE QUEUE
# ============================================================================
def delete_message(message_id, chat_id=None, left=None):
	"""
	Deletes a message using the queue (async). `left` is what it ends up saying
	if it is too old to be deleted: without it, what it says.
	"""
	if chat_id is None:
		chat_id = get_reply_chat_id()
	pressed = (_pressed_message(chat_id, message_id) or {}).get("text")
	if getattr(_reply_context, "vacant", None) == (chat_id, message_id):
		_reply_context.vacant = None
	# Whoever reads where it was opened from does so before deleting it.
	clear_start_origin(chat_id, message_id)
	message_queue.add_message(_delete_message_direct, chat_id, message_id, left, pressed, wait_for_result=False)

def send_message(chat_id=None, message=None, reply_markup=None, parse_mode="html", disable_web_page_preview=True):
	"""Sends a message using the queue (waits for result to get the message_id)"""
	if chat_id is None:
		chat_id = get_reply_chat_id()
	expected = getattr(_reply_context, "pressed_screen", None)
	# A menu opened from /start: painted on the message it was opened from,
	# and with the way back to it.
	menu = _claim_start_menu(chat_id, reply_markup, message)
	# Or the one being left, whatever this is.
	vacant = take_vacant_message(chat_id)
	over = (menu and menu["message"]) or (vacant and vacant[1])
	if vacant and vacant[1] != over:
		delete_message(vacant[1], vacant[0])
	asked_markup = reply_markup
	if over:
		reply_markup = _with_way_back(chat_id, over, asked_markup, elsewhere=bool(menu))
		if menu:
			reply_markup = add_start_back(reply_markup, menu["origin"])
		edited = message_queue.add_message(_paint_over_direct, chat_id, over, message or "", parse_mode, reply_markup,
											expected if _pressed_message(chat_id, over) else None, pressed_by(), leaves=True, wait_for_result=True)
		if edited:
			if menu:
				set_start_origin(chat_id, over, menu["origin"])
			else:
				clear_start_origin(chat_id, over)
			return edited
		if edited is None:
			# Gone, or past editing: sent as it always was.
			delete_message(over, chat_id)
	reply_markup = _with_way_back(chat_id, None, asked_markup, elsewhere=bool(menu))
	if menu:
		reply_markup = add_start_back(reply_markup, menu["origin"])
	message_thread_id = get_reply_thread_id(chat_id)
	sent = message_queue.add_message(_send_message_direct, chat_id, message, reply_markup, parse_mode, disable_web_page_preview, message_thread_id, sends_silently(), wait_for_result=True, idempotent=False)
	if menu and sent:
		set_start_origin(chat_id, sent.message_id, menu["origin"])
	return sent

def send_message_to_notification_channel(chat_id=None, message=None, reply_markup=None, parse_mode="html", disable_web_page_preview=True):
	"""
	Sends a container status change notification. It goes to
	the notification channel when one is configured, otherwise it
	is delivered like any other message (the chat being answered, or
	TELEGRAM_GROUP when there is no interaction going on). In the channel the
	bot takes no press, so the names that open something are only names.
	"""
	if chat_id is None:
		chat_id = notification_channel()
	if chat_id is None or chat_id == '':
		return send_message(message=message, reply_markup=reply_markup, parse_mode=parse_mode, disable_web_page_preview=disable_web_page_preview)
	return send_message(chat_id=chat_id, message=buttons.without_buttons(message), reply_markup=reply_markup, parse_mode=parse_mode, disable_web_page_preview=disable_web_page_preview)

def send_failure(message, send=None, reply_markup=None):
	"""Says that something went wrong, with a sound whoever it is for. `send` as in replace_message."""
	with sounding(True):
		return send(message) if send else send_message(message=message, reply_markup=reply_markup)

def replace_message(sent, message, reply_markup=None, send=None, failed=False, anew=False):
	"""
	Paints `message` over one sent before —the line saying it was being worked
	on— and returns it. Sent anew, with `send` when it is not for the chat
	being answered, when there was none or it cannot be edited. And when it says
	that something `failed`, which has to make a sound, and an edit does not.
	Or `anew` always, for what the chat keeps a record of: an edit has the time
	of the message it is painted on, and an update may answer a notice of days
	ago.
	"""
	if failed or anew:
		if sent:
			# Too old to be deleted, it goes back to what it was, if that is known.
			before = read_cache_item(_previous_screen_key(sent.chat.id, sent.message_id)) or {}
			delete_message(sent.message_id, sent.chat.id, left=before.get("text") or message)
		if failed:
			return send_failure(message, send, reply_markup)
		return send(message) if send else send_message(message=message, reply_markup=reply_markup)
	if sent:
		edited = message_queue.add_message(_paint_over_direct, sent.chat.id, sent.message_id, message, "html", reply_markup, wait_for_result=True)
		if edited:
			return edited
		delete_message(sent.message_id, sent.chat.id)
	return send(message) if send else send_message(message=message, reply_markup=reply_markup)

def send_document(chat_id=None, document=None, reply_markup=None, caption=None, parse_mode="html", over=None):
	"""
	Sends a document using the queue (waits for result to get the message_id).
	`over` is the message saying it was on its way, which becomes the document.
	"""
	if over:
		edited = message_queue.add_message(_edit_into_document_direct, over.chat.id, over.message_id, document, reply_markup, caption, parse_mode, wait_for_result=True, idempotent=False)
		if edited:
			return edited
		delete_message(over.message_id, over.chat.id)
	if chat_id is None:
		chat_id = get_reply_chat_id()
	message_thread_id = get_reply_thread_id(chat_id)
	return message_queue.add_message(_send_document_direct, chat_id, document, reply_markup, caption, parse_mode, message_thread_id, sends_silently(), wait_for_result=True, idempotent=False)

def send_with_file(text, document, caption, reply_markup, over):
	"""
	Turns `over`, the message saying it was coming, into a text with a file in
	it, where the text has buttons.FILE. Where that cannot be, into the file,
	with `caption`: under one there is no room for more.
	"""
	if over:
		edited = message_queue.add_message(_edit_with_file_direct, over.chat.id, over.message_id, text, document, reply_markup,
											wait_for_result=True, idempotent=False)
		if edited:
			return edited
	return send_document(document=document, reply_markup=reply_markup, caption=caption, over=over)

def edit_message_text(text, chat_id, message_id, parse_mode="html", reply_markup=None, opens=False, gone=None):
	"""
	Edits the text of a message using the queue (async, does not block on
	failure). With `opens` it is another screen, which is not painted on that
	of a button pressed later; see superseded. `gone` as in _queue_repaint.
	"""
	reply_markup = with_start_back(chat_id, message_id, reply_markup)
	if opens:
		_paints_its_own(chat_id, message_id)
		message_queue.add_message(_open_screen_direct, chat_id, message_id, text, parse_mode, reply_markup, pressed_by(), wait_for_result=False)
		return
	_queue_repaint(chat_id, message_id, text, parse_mode, reply_markup, wait=False, gone=gone)

def _queue_repaint(chat_id, message_id, text, parse_mode, reply_markup, wait, gone=None):
	"""
	Queues an edit that is the same screen again, for as long as it is there.
	It is told by the one the button was on, or by `gone`, asked when its turn
	comes: for what knows by itself what it is about, and can have been left
	and come back to.
	"""
	screen = getattr(_reply_context, "pressed_screen", None) if gone is None and _pressed_message(chat_id, message_id) else None
	if screen is None and gone is None:
		return message_queue.add_message(_edit_message_text_direct, chat_id, message_id, text, parse_mode, reply_markup, wait_for_result=wait)
	return message_queue.add_message(_repaint_direct, chat_id, message_id, text, parse_mode, reply_markup, screen, pressed_by(), gone, wait_for_result=wait)

def edit_message_text_sync(text, chat_id, message_id, parse_mode="html", reply_markup=None, gone=None):
	"""
	Edits the text of a message using the queue, and waits for it: the edited
	message, or None when it could not be edited —gone, or nothing changed.
	`gone` as in _queue_repaint.
	"""
	reply_markup = with_start_back(chat_id, message_id, reply_markup)
	return _queue_repaint(chat_id, message_id, text, parse_mode, reply_markup, wait=True, gone=gone)

def _pressed_rich_text(chat_id, message_id):
	"""
	The text of the message whose button is being pressed, when it carries its
	buttons inside: they are part of it, and changing them is painting it all
	again. None for one with its keyboard under it, sent by an older version.
	"""
	pressed = _pressed_message(chat_id, message_id)
	return pressed["text"] if pressed and pressed["rich"] else None

def edit_message_reply_markup(chat_id, message_id, reply_markup):
	"""Edits the markup of a message using the queue (async). None takes all its buttons away, the ones in its text too."""
	reply_markup = with_start_back(chat_id, message_id, reply_markup)
	text = _pressed_rich_text(chat_id, message_id)
	if text:
		if reply_markup is None:
			text = buttons.without_buttons(text)
		_queue_repaint(chat_id, message_id, text, "html", reply_markup, wait=False)
		return
	message_queue.add_message(_edit_message_reply_markup_direct, chat_id, message_id, reply_markup, wait_for_result=False)

def edit_message_reply_markup_sync(chat_id, message_id, reply_markup):
	"""Edits the markup of a message using the queue (sync, waits for confirmation)"""
	reply_markup = with_start_back(chat_id, message_id, reply_markup)
	text = _pressed_rich_text(chat_id, message_id)
	if text:
		return _queue_repaint(chat_id, message_id, text, "html", reply_markup, wait=True)
	return message_queue.add_message(_edit_message_reply_markup_direct, chat_id, message_id, reply_markup, wait_for_result=True)

def self_update_running(client):
	"""
	Whether the updater is at work. One that ended and was left behind is
	removed: with its name taken, no other could be started until the bot was
	restarted.
	"""
	try:
		updater = client.containers.get(UPDATER_CONTAINER_NAME)
	except docker.errors.NotFound:
		return False
	if updater.status in STATES_UP:
		return True
	updater.remove(force=True)
	return False


# How often the bot looks at whether its updater has ended, and until when.
UPDATER_LOOK_EVERY = 5
UPDATER_LOOK_SECONDS = 3600

def wait_for_updater(updater):
	"""
	Tells how the bot's own update went when the bot is still here to: then
	the updater gave up before touching it, over an image it could not pull,
	and nobody was told. When it goes through this bot is gone, and the one
	that comes back does it.
	"""
	deadline = time.monotonic() + UPDATER_LOOK_SECONDS
	while time.monotonic() < deadline:
		time.sleep(UPDATER_LOOK_EVERY)
		try:
			updater.reload()
		except docker.errors.NotFound:
			return
		except Exception as e:
			debug(f"Could not look at the updater: {e}")
			continue
		if updater.status not in STATES_UP:
			delete_updater()
			return


def delete_updater():
	"""
	Removes what is left of the bot's own update, if there was one, and says
	how it went, which its exit code tells: brought back after an update that
	failed, the bot said it had been updated.
	"""
	container_id = get_container_id_by_name(UPDATER_CONTAINER_NAME)
	if container_id:
		container = local_manager().client.containers.get(container_id)
		updated = True
		try:
			updater_image = container.image.id
			# It finishes what it is doing before it stops.
			stop_container(container)
			container.reload()
			updated = (container.attrs.get("State") or {}).get("ExitCode") not in (1, 2)
			why = None if updated else log_excerpt(container.logs(tail=EVENT_LOG_LINES).decode("utf-8", errors="replace"))
			container.remove()
			previous = store.state_get("self_update_from")
			store.state_set("self_update_from", None)
			own = own_container()
			own_ref = make_ref(own[0], own[1]) if own else None
			result = update_result_text(host_registry.local_host_id(), own_container_name(),
										previous if updated else None, VERSION if updated and previous else None, ok=updated, ref=own_ref)
			with sounding(not updated):
				send_message(message=f"{result}\n{folded(get_text('container_last_logs'), why)}" if why else result)
			local_manager().client.images.remove(updater_image)
		except Exception as e:
			error(f"Could not delete container {UPDATER_CONTAINER_NAME}. Error: [{e}]")
		if not updated:
			return
		# What every other update does once it is through, and the bot that
		# updated itself went down before it could.
		try:
			own_name = own_container_name()
			if own_name:
				owner = local_manager()
				tell_unraid_updated(owner, owner.client.containers.get(own_name))
		except Exception as e:
			debug(f"Could not tell Unraid about my own update: {e}")

def check_own_container():
	"""
	Works out which container the bot is, and says so in the log.

	It used to be told, in CONTAINER_NAME, and refused to start without it.
	Now it finds out: own_container() reads the ids out of /proc and asks the
	local daemon which one is real. See own_container.py for why that works
	where the hostname does not.

	Three outcomes, and none of them stops the bot:

	- Found it. If CONTAINER_NAME is still in the docker-compose, the log says
	  it can go.
	- Could not, but CONTAINER_NAME is set. The safeguards fall back to
	  matching that name on the local host, which is what 4.x did.
	- Could not, and there is no name either. Everything works except knowing
	  which container is the bot, so the bot can be stopped or deleted from
	  its own menus. That is worth a warning, and not worth refusing to start
	  over: outside a container there is nothing to protect, and inside one
	  this has never been observed to fail.
	"""
	own = own_container()
	if own:
		_, container_id, name = own
		debug(f"I am {name} ({container_id[:CONTAINER_ID_LENGTH]}), worked out on my own")
		if CONTAINER_NAME:
			warning("CONTAINER_NAME is no longer needed: the bot identifies its own "
					"container. You can remove it from the docker-compose.")
		return
	if CONTAINER_NAME:
		warning(f"Could not identify my own container, falling back to the name "
				f"{CONTAINER_NAME} on the local host")
		return
	warning("Could not identify my own container, and CONTAINER_NAME is not set: "
			"I cannot update myself, and I will not stop myself from being stopped or deleted from my own menus")

def get_my_architecture(host_id=None):
	"""
	The architecture of a host, in Docker Hub's naming.

	Of the host the container lives on, not of the bot's: with a Raspberry Pi
	managed from an x86 machine, filtering by the bot's own architecture
	offered the Pi tags it cannot run.
	"""
	try:
		info = manager(host_id or host_registry.local_host_id()).client.info()
		architecture_docker = info['Architecture']
		return docker_architectures.get(architecture_docker, architecture_docker)
	except Exception as e:
		error(f"Error getting Docker architecture: [{e}]")
		return None

# Docker Hub under the names it also answers to. `docker.io/library/nginx` is
# how a lot of compose files spell `nginx`, and asking Docker Hub's API for a
# repository called `docker.io/library/nginx` found nothing.
DOCKER_HUB_PREFIXES = ("docker.io/", "index.docker.io/", "registry-1.docker.io/")

# linuxserver.io publishes the same images on Docker Hub, whose API says when
# each tag was pushed and for which architectures; lscr.io itself is a plain
# registry and says neither.
DOCKER_HUB_MIRRORS = ("lscr.io/",)

# A registry lists its tags in alphabetical order, in pages: everything has to
# be read to find the newest. Capped, so a repository with an absurd number of
# tags costs a bounded wait.
REGISTRY_TAG_PAGE_SIZE = 1000
REGISTRY_TAG_MAX_PAGES = 20
REGISTRY_TAGS_SHOWN = 20


def split_registry(repo_name):
	"""
	(registry, repository) for an image repository; registry None for Docker Hub.

	The first component is a registry when Docker would read it as one: it has
	a dot or a port, or it is localhost.
	"""
	for prefix in DOCKER_HUB_PREFIXES + DOCKER_HUB_MIRRORS:
		if repo_name.startswith(prefix):
			return None, repo_name[len(prefix):]
	first, _, rest = repo_name.partition("/")
	if rest and ("." in first or ":" in first or first == "localhost"):
		return first, rest
	return None, repo_name


def get_docker_tags(repo_name, host_id=None):
	"""Tags to offer for an image repository, newest first."""
	try:
		registry, repository = split_registry(repo_name)
		if registry is None:
			debug(f"Getting tags from DockerHub for {repo_name}")
			return get_docker_tags_from_DockerHub(repository, host_id)
		debug(f"Getting tags from {registry} for {repository}")
		return get_docker_tags_from_registry(registry, repository)
	except Exception as e:
		error(f"Failed to get tags for {repo_name}: {str(e)}")
		return []

def get_docker_tags_from_DockerHub(repo_name, host_id=None):
	architecture = get_my_architecture(host_id)
	if architecture is None:
		return []

	# Handle official Docker Hub images (e.g., redis, nginx, postgres)
	# Official images need 'library/' prefix in the API URL
	if '/' not in repo_name:
		# Official image - add library/ prefix
		full_repo_name = f"library/{repo_name}"
	else:
		# User image - use as-is
		full_repo_name = repo_name

	url = f"https://hub.docker.com/v2/repositories/{full_repo_name}/tags?page_size=99"
	try:
		response = requests.get(url, timeout=10)
		if response.status_code == 404:
			raise Exception(f'Repository not found: {repo_name}')
		elif response.status_code != 200:
			raise Exception(f'Error calling to {url}: {response.status_code}')

		data = response.json()
		tags = data.get('results', [])
		filtered_tags = []
		for tag in tags:
			# None, and not empty, for one whose images are not there any more.
			for image in tag.get('images') or []:
				if image.get('architecture') == architecture:
					filtered_tags.append(tag['name'])
					break

		# If no tags found for this architecture, return all tags
		if not filtered_tags and tags:
			debug(f"No tags found for architecture {architecture} in {repo_name}, returning all tags")
			filtered_tags = [tag['name'] for tag in tags]

		return filtered_tags
	except Exception as e:
		error(f"Error getting tags from DockerHub for {repo_name}: {e}")
		raise


_STABLE_VERSION = re.compile(r"v?\d+(?:\.\d+)*")


def sort_tags_newest_first(tags):
	"""
	Version tags newest first, by their numbers rather than alphabetically.

	A registry hands tags over in alphabetical order, and taking the first
	twenty of those offered Home Assistant's 2021 releases and Plex's from
	2020 — a /changetag that read as a list of upgrades and was a list of
	downgrades. Released versions (`2025.10.1`, `v1.2`) come first; then the
	named ones (`latest`, `stable`), which mean something without numbers;
	then everything else with a version in it (`2025.11.0b1`,
	`version-1.43.4-ls326`).
	"""
	def numbers(tag):
		return tuple(int(n) for n in re.findall(r"\d+", tag))

	stable = sorted((t for t in tags if _STABLE_VERSION.fullmatch(t)), key=numbers, reverse=True)
	named = sorted(t for t in tags if not re.search(r"\d", t))
	rest = sorted((t for t in tags if t not in stable and t not in named), key=numbers, reverse=True)
	return stable + named + rest


# The most a registry answer is read to. The registry is whatever an image
# name says, so it may be anyone's, and a tag list of hundreds of megabytes
# was read whole, up to twenty pages of it.
REGISTRY_MAX_BYTES = 5 * 1024 * 1024


def _is_private_host(host):
	"""Whether a host is written as a loopback, private or link-local address."""
	if (host or "").lower() == "localhost":
		return True
	try:
		address = ipaddress.ip_address(host)
	except ValueError:
		return False
	return address.is_private or address.is_loopback or address.is_link_local


def _realm_allowed(realm, url):
	"""
	Whether the bot may ask `realm` for the token `url` wants.

	The realm comes in the registry's own answer and was asked whatever it
	was: an http address, or one inside the user's network handed out by a
	registry on the internet, had the bot make that request from in there.
	So https, and a private address only for a registry that is private too;
	plain http only for a registry on localhost, as Docker itself allows.
	"""
	realm_parts, url_parts = urlsplit(realm), urlsplit(url)
	if not realm_parts.hostname:
		return False
	if realm_parts.scheme == "http":
		return realm_parts.hostname in ("localhost", "127.0.0.1") and url_parts.hostname in ("localhost", "127.0.0.1")
	if realm_parts.scheme != "https":
		return False
	return not _is_private_host(realm_parts.hostname) or _is_private_host(url_parts.hostname)


def _registry_json(response):
	"""A registry answer's JSON, read only up to REGISTRY_MAX_BYTES."""
	if not hasattr(response, "iter_content"):
		return response.json()
	body = bytearray()
	for chunk in response.iter_content(65536):
		body += chunk
		if len(body) > REGISTRY_MAX_BYTES:
			response.close()
			raise ValueError(f"registry answer larger than {REGISTRY_MAX_BYTES} bytes")
	return json.loads(body.decode("utf-8") or "null")


def _registry_get(url, session):
	"""
	A registry request, with the anonymous token most of them want first.

	Redirects are not followed: the tag list and the token are not answers a
	registry redirects, and following them let any registry send the bot to
	any address.
	"""
	response = session.get(url, timeout=10, stream=True, allow_redirects=False)
	if response.status_code == 401:
		challenge = response.headers.get("WWW-Authenticate", "")
		if challenge.lower().startswith("bearer"):
			fields = dict(re.findall(r'(\w+)="([^"]*)"', challenge))
			realm = fields.get("realm", "")
			if not _realm_allowed(realm, url):
				warning(f"Not asking {realm!r} for a token: {url} is not allowed to send the bot there")
				return response
			token_response = session.get(realm, timeout=10, stream=True, allow_redirects=False, params={
				key: fields[key] for key in ("service", "scope") if key in fields})
			body = _registry_json(token_response) if token_response.ok else {}
			body = body if isinstance(body, dict) else {}
			token = body.get("token") or body.get("access_token")
			if token:
				session.headers["Authorization"] = f"Bearer {token}"
				response = session.get(url, timeout=10, stream=True, allow_redirects=False)
	return response


def get_docker_tags_from_registry(registry, repo_name):
	"""
	Tags from any registry speaking the Docker Registry API: ghcr.io, quay.io,
	a private one on the user's NAS.

	HTTPS first, and plain HTTP after it only for the addresses Docker itself
	allows it for without configuration: localhost.
	"""
	schemes = ["https"]
	host = registry.split(":")[0]
	if host in ("localhost", "127.0.0.1"):
		schemes.append("http")
	for scheme in schemes:
		session = requests.Session()
		tags = []
		path = f"/v2/{repo_name}/tags/list?n={REGISTRY_TAG_PAGE_SIZE}"
		try:
			for _ in range(REGISTRY_TAG_MAX_PAGES):
				response = _registry_get(f"{scheme}://{registry}{path}", session)
				if response.status_code != 200:
					error(f"{registry} answered {response.status_code} listing the tags of {repo_name}")
					return []
				listed = _registry_json(response)
				tags.extend(t for t in ((listed.get("tags") if isinstance(listed, dict) else None) or []) if isinstance(t, str) and t)
				# The next page, if any, is announced in a Link header.
				match = re.search(r"<([^>]+)>\s*;\s*rel=\"?next\"?", response.headers.get("Link", ""))
				if not match:
					break
				path = match.group(1)
			else:
				debug(f"Stopped reading the tags of {registry}/{repo_name} after {REGISTRY_TAG_MAX_PAGES} pages")
		except requests.exceptions.RequestException as e:
			debug(f"Could not reach {scheme}://{registry}: {e}")
			continue
		except ValueError as e:
			error(f"{registry} gave an answer that could not be read listing the tags of {repo_name}: {e}")
			return []
		if not tags:
			debug(f"No tags returned by {registry} for {repo_name}")
		return sort_tags_newest_first(list(dict.fromkeys(tags)))[:REGISTRY_TAGS_SHOWN]
	error(f"Could not reach the registry {registry} to list the tags of {repo_name}")
	return []

def register_bot_commands():
	"""
	Publishes the command menu to Telegram.

	Telegram keeps this list on its side, already translated, so it has to be
	sent again whenever the language changes or the menu would stay in the
	language that was configured when the bot started.
	"""
	bot.set_my_commands([
		telebot.types.BotCommand("/start", get_text("menu_start")),
		telebot.types.BotCommand("/list", get_text("menu_list")),
		telebot.types.BotCommand("/run", get_text("menu_run")),
		telebot.types.BotCommand("/stop", get_text("menu_stop")),
		telebot.types.BotCommand("/restart", get_text("menu_restart")),
		telebot.types.BotCommand("/delete", get_text("menu_delete")),
		telebot.types.BotCommand("/exec", get_text("menu_exec")),
		telebot.types.BotCommand("/checkupdate", get_text("menu_update")),
		telebot.types.BotCommand("/updateall", get_text("menu_update_all")),
		telebot.types.BotCommand("/changetag", get_text("menu_change_tag")),
		telebot.types.BotCommand("/logs", get_text("menu_logs")),
		telebot.types.BotCommand("/logfile", get_text("menu_logfile")),
		telebot.types.BotCommand("/schedule", get_text("menu_schedule")),
		telebot.types.BotCommand("/settings", get_text("menu_settings")),
		telebot.types.BotCommand("/compose", get_text("menu_compose")),
		telebot.types.BotCommand("/prune", get_text("menu_prune")),
		telebot.types.BotCommand("/mute", get_text("menu_mute")),
		telebot.types.BotCommand("/info", get_text("menu_info")),
		telebot.types.BotCommand("/ports", get_text("menu_ports")),
		telebot.types.BotCommand("/version", get_text("menu_version")),
		telebot.types.BotCommand("/donate", get_text("menu_donate")),
		telebot.types.BotCommand("/donors", get_text("menu_donors"))
		])


# How long a stop waits for the messages still queued, so the last thing the
# bot said reaches Telegram. Docker's default grace period is 10 s.
STOP_MESSAGES_SECONDS = 5

_stopping = False


def _stop_on_signal(signum, frame):
	"""
	What `docker stop` sends. Python running as a container's first process
	ignores SIGTERM unless something handles it, so the bot kept running until
	Docker killed it at the end of the grace period: every restart, every
	recreation and every self-update waited ten seconds for nothing.

	An update of another container that is halfway through is let finish: cut
	short, it leaves `<name>_old` behind. Docker still kills the bot if it
	takes longer than the grace period, which is what happened before anyway.
	Then whatever is queued for Telegram goes out, and the bot exits.

	Raises instead of asking the poller to stop: that would wait for the
	current long poll, up to a minute.
	"""
	global _stopping
	if _stopping:
		return
	_stopping = True
	debug(f"Received {signal.Signals(signum).name}, stopping")
	# The dependents an update stops and starts again count too: stopping
	# while they wait for their parent left them stopped, and a manual stop
	# is one their restart policy does not undo.
	if updates_in_progress() or dependents_in_progress():
		debug(f"Waiting for {updates_in_progress()} update(s) and {dependents_in_progress()} dependent restart(s) to finish before stopping")
		while updates_in_progress() or dependents_in_progress():
			time.sleep(0.5)
	if not message_queue.drain(STOP_MESSAGES_SECONDS):
		warning(f"Stopping with messages still queued after {STOP_MESSAGES_SECONDS}s")
	debug("Stopped")
	raise SystemExit(0)


# What the image's HEALTHCHECK reads. Touched through the same workers that
# answer commands and buttons, so it goes stale when every one of them is
# stuck: alive, but deaf, which is what a health check is for.
HEARTBEAT_PATH = "/tmp/dcb-heartbeat"
HEARTBEAT_SECONDS = 30


def _beat():
	try:
		with open(HEARTBEAT_PATH, "a"):
			pass
		os.utime(HEARTBEAT_PATH, None)
	except OSError as e:
		debug(f"Could not write the heartbeat: {e}")


def _heartbeat_loop():
	while True:
		pool = getattr(bot, "worker_pool", None)
		if pool is not None:
			pool.put(_beat)
		else:
			_beat()
		time.sleep(HEARTBEAT_SECONDS)


def main():
	"""
	Starts the daemons, publishes the command menu and begins polling.

	Called by the entry point once every module that registers commands
	and callbacks has been imported, so nothing is missing by the time
	the first message arrives.
	"""
	debug(f"Starting bot version {VERSION}")
	signal.signal(signal.SIGTERM, _stop_on_signal)
	_beat()
	threading.Thread(target=_heartbeat_loop, name="heartbeat", daemon=True).start()

	# One event stream per host, kept in step with what is configured.
	event_monitors.start()
	# The update daemon always starts. It consults the check_updates setting on
	# every pass, so switching checks back on from /settings takes effect without
	# recreating the container.
	updateMonitor = DockerUpdateMonitor()
	updateMonitor.demonio_update()
	debug(f"Update daemon started (checks {'enabled' if store.get('bot.check_updates') else 'disabled'})")

	# Imported here and not at the top: schedules builds on this module.
	import schedules
	schedules.scheduler.start()
	debug("Schedule daemon started")

	# The session cache is interface state in the storage volume: without a
	# sweep it only ever grows, one file per menu opened.
	_schedule_cache_sweep()

	# Neither is a reason not to start. Raised from here, a Telegram not yet
	# reachable after a reboot, or a local Docker not answering, put the
	# container in a restart loop with nothing said anywhere.
	try:
		register_bot_commands()
	except Exception as e:
		warning(f"Could not publish the command menu: {e}")
	try:
		delete_updater()
	except Exception as e:
		warning(f"Could not look for a leftover updater container: {e}")
	check_own_container()
	check_mute()
	# Before the start message and before any notification: a mute written
	# while the bot was stopped is in force from the first moment.
	check_external_mute()
	threading.Thread(target=_external_mute_loop, name="external-mute", daemon=True).start()
	send_message(message=build_starting_message())
	if _migration.ask_for_language:
		ask_initial_language()
	telemetry_client.start()
	bot.infinity_polling(timeout=60)
